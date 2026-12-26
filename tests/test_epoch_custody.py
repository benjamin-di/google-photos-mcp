"""Regression tests for Slice 1A: epoch-keyed service registry, verifiable snapshot pairs,
staged/epoch-fenced login writers, and thread-safe aggregate daily budgets."""

from __future__ import annotations

import hashlib
import json
import shutil
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest
from conftest import EMAIL, SESSION_FIXTURE, session_dir, write_meta
from signin_window.service import Windows

from photos_login.keeper import Keeper
from photos_login.profiles import SIGNED_IN, Paths
from photos_login.windows import SignIn
from photos_maintenance.snapshot import (
    ExportCookie,
    SnapshotMeta,
    publish_snapshot,
    stage_snapshot,
)
from photos_mcp import accounts, server
from photos_mcp import session_export as export
from photos_mcp.config import Settings
from photos_mcp.connections_auth import BrowserStore
from photos_mcp.errors import PhotosError
from photos_mcp.registry import Accounts
from photos_mcp.session import read_snapshot, synthesise_templates
from photos_mcp.state import StateStore

OTHER = "second@example.com"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36"


def make_settings(tmp_path: Path, *, daily_rpc_budget: int = 100, daily_thumb_budget: int = 50) -> Settings:
    return Settings.from_env(
        {
            "GOOGLE_PHOTOS_EXPECTED_EMAIL": EMAIL,
            "PHOTOS_SESSION_DIR": str(tmp_path / "session"),
            "PHOTOS_STATE_DIR": str(tmp_path / "state"),
            "PHOTOS_ACCOUNT_SESSIONS_DIR": str(tmp_path / "sessions"),
            "PHOTOS_DEFAULT_ACCOUNT": "main",
            "PHOTOS_DAILY_RPC_BUDGET": str(daily_rpc_budget),
            "PHOTOS_DAILY_THUMB_BUDGET": str(daily_thumb_budget),
        }
    )


def _publish_snapshot(directory: Path, generation: int, email: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    shutil.copy(SESSION_FIXTURE / "cookies.txt", directory / "cookies.txt")
    write_meta(directory, generation, email)


# -- 1. Epoch-keyed service registry ----------------------------------------------------------------------------------


def test_registry_is_extracted_from_server():
    from photos_mcp import registry

    assert registry.Accounts is server.Accounts


def test_further_account_epoch_advance_rebuilds_session_and_clears_dead_gen_preserving_budgets_and_breaker(tmp_path):
    settings = make_settings(tmp_path, daily_rpc_budget=100, daily_thumb_budget=50)
    controls = BrowserStore(settings.state_dir / "connections")
    accounts.add(settings, "second", rpc_budget=40, thumb_budget=20, email=OTHER)
    controls.set_control("second", 0)
    _publish_snapshot(settings.account_sessions_dir / "second", 5, OTHER)

    registry = server.Accounts.from_settings(settings)
    svc1 = registry.get("second")
    assert svc1.status()["session"]["generation"] == 5
    svc1.state.take("rpc", 7)
    svc1.state.take("thumb", 3)
    svc1.state.take("write", 2)
    svc1.state.trip_breaker()
    svc1.state.mark_dead(5, "session_expired")
    assert svc1.state.dead_code(1) == "session_expired"

    # Disconnect -> forget deletes session_dir -> reconnect restarts generation at 1.
    controls.set_control("second", 2)
    with pytest.raises(PhotosError) as caught:
        registry.get("second")
    assert caught.value.code == "connection_disconnected"
    shutil.rmtree(settings.account_sessions_dir / "second")
    _publish_snapshot(settings.account_sessions_dir / "second", 1, OTHER)
    controls.set_control("second", 0)

    svc2 = registry.get("second")
    assert svc2 is not svc1
    assert svc2._t is not svc1._t
    assert svc2.state.dead_code(1) is None
    status = svc2.status()
    assert status["session"]["generation"] == 1
    assert status["session"]["state"] == "blocked"  # breaker preserved; not session_expired
    # Budgets and shared breaker are preserved.
    budgets = svc2.state.describe()["budgets"]
    assert budgets["rpc_left"] == 33
    assert budgets["thumb_left"] == 17
    assert budgets["write_left"] == settings.daily_write_budget - 2
    assert status["breaker"]["open"] is True


def test_default_account_epoch_advance_rebuilds_session_and_clears_dead_gen_preserving_budgets_and_breaker(tmp_path):
    settings = make_settings(tmp_path, daily_rpc_budget=100, daily_thumb_budget=50)
    controls = BrowserStore(settings.state_dir / "connections")
    controls.set_control(settings.default_account, 0)
    _publish_snapshot(settings.session_dir, 5, EMAIL)

    registry = server.Accounts.from_settings(settings)
    svc1 = registry.get(None)
    assert svc1.status()["session"]["generation"] == 5
    svc1.state.take("rpc", 9)
    svc1.state.take("thumb", 4)
    svc1.state.take("write", 1)
    svc1.state.trip_breaker()
    svc1.state.mark_dead(5, "session_expired")
    assert svc1.state.dead_code(1) == "session_expired"

    # Disconnect -> forget deletes session_dir -> reconnect restarts generation at 1.
    controls.set_control(settings.default_account, 2)
    with pytest.raises(PhotosError) as caught:
        registry.get(None)
    assert caught.value.code == "connection_disconnected"
    shutil.rmtree(settings.session_dir)
    _publish_snapshot(settings.session_dir, 1, EMAIL)
    controls.set_control(settings.default_account, 0)

    svc2 = registry.get(None)
    assert svc2 is not svc1
    assert svc2._t is not svc1._t
    assert svc2.state.dead_code(1) is None
    status = svc2.status()
    assert status["session"]["generation"] == 1
    assert status["session"]["state"] == "blocked"  # breaker preserved; not session_expired
    # Budgets and shared breaker are preserved.
    budgets = svc2.state.describe()["budgets"]
    assert budgets["rpc_left"] == 91
    assert budgets["thumb_left"] == 46
    assert budgets["write_left"] == settings.daily_write_budget - 1
    assert status["breaker"]["open"] is True


# -- 2. Verifiable atomic snapshot pair -------------------------------------------------------------------------------


def test_session_export_writes_cookies_sha256_and_reader_rejects_torn_pair(tmp_path):
    out_dir = tmp_path / "snap"
    export.import_cookies(SESSION_FIXTURE / "cookies.txt", email=EMAIL, user_agent=UA, out_dir=out_dir)
    meta = json.loads((out_dir / "meta.json").read_text(encoding="utf-8"))
    expected = hashlib.sha256((out_dir / "cookies.txt").read_bytes()).hexdigest()
    assert meta["cookies_sha256"] == expected
    assert read_snapshot(out_dir).generation == 1

    # Mutate cookies.txt to simulate a torn pair: reader must reject as session_unavailable.
    tampered = (out_dir / "cookies.txt").read_text(encoding="utf-8").replace("fake-sid-value", "torn-sid-value")
    (out_dir / "cookies.txt").write_text(tampered, encoding="utf-8")
    with pytest.raises(PhotosError) as caught:
        read_snapshot(out_dir)
    assert caught.value.code == "session_unavailable"


def test_maintenance_snapshot_writes_cookies_sha256_and_reader_verifies_it(tmp_path):
    export_dir = tmp_path / "maint"
    export_dir.mkdir(mode=0o700)
    cookies = [
        ExportCookie("google.com", False, "/", True, 0, "SID", "fake-sid"),
        ExportCookie("photos.google.com", True, "/", True, 0, "OSID", "fake-osid"),
        ExportCookie("photos.fife.usercontent.google.com", True, "/", True, 0, "OSID", "fake-fife"),
    ]
    meta = SnapshotMeta(
        generation=2,
        email=EMAIL,
        user_agent=UA,
        chromium_major=149,
        verified_at=datetime(2026, 3, 14, 12, 0, tzinfo=UTC),
        headers=synthesise_templates(UA),
    )
    staging = stage_snapshot(export_dir, cookies, meta)
    publish_snapshot(export_dir, staging)
    written_meta = json.loads((export_dir / "meta.json").read_text(encoding="utf-8"))
    expected = hashlib.sha256((export_dir / "cookies.txt").read_bytes()).hexdigest()
    assert written_meta["cookies_sha256"] == expected
    assert read_snapshot(export_dir).generation == 2


def test_legacy_snapshot_without_cookies_sha256_still_loads(tmp_path):
    directory = session_dir(tmp_path, generation=7)
    meta = json.loads((directory / "meta.json").read_text(encoding="utf-8"))
    assert "cookies_sha256" not in meta
    assert read_snapshot(directory).generation == 7


# -- 3. Stage + epoch-fence photos_login writers ----------------------------------------------------------------------


def test_stale_epoch_keeper_export_is_refused_and_does_not_overwrite_newer_snapshot(tmp_path):
    paths = Paths(profiles=tmp_path / "profiles", sessions=tmp_path / "sessions")
    controls = BrowserStore(tmp_path / "controls")
    controls.set_control("second", 0)
    paths.profile("second").mkdir(parents=True)
    _publish_snapshot(paths.session("second"), 3, EMAIL)
    paths.record("second", SIGNED_IN, email=EMAIL, generation=3)

    def stale_refresher(*, profile, session_dir, email, min_generation):
        # Rotate epoch and write a newer epoch's snapshot before this stale refresher finishes.
        controls.set_control("second", 2)
        _publish_snapshot(paths.session("second"), 99, OTHER)
        controls.set_control("second", 0)
        # Now the stale refresher writes its export into session_dir (which must be a staging dir).
        _publish_snapshot(session_dir, min_generation + 1, EMAIL)
        return {"email": EMAIL, "generation": min_generation + 1}

    keeper = Keeper(paths, threading.Lock(), controls=controls, refresher=stale_refresher)
    assert keeper.refresh_one("second") is None
    # The newer epoch's snapshot in /sessions/second must be untouched!
    live_meta = json.loads((paths.session("second") / "meta.json").read_text(encoding="utf-8"))
    assert live_meta["generation"] == 99 and live_meta["email"] == OTHER


def test_stale_epoch_signin_window_export_is_refused_and_does_not_overwrite_newer_snapshot(tmp_path):
    paths = Paths(profiles=tmp_path / "profiles", sessions=tmp_path / "sessions")
    controls = BrowserStore(tmp_path / "controls")
    controls.set_control("second", 1)  # sign-in attempt starts while suspended=1

    def stale_sign_in(
        *, profile, session_dir, layout, env, email, taken, min_generation, cancel, deadline, on_state, require_policy
    ):
        on_state("waiting", "accounts.google.com")
        on_state("saving", "photos.google.com")
        # Rotate epoch and publish a newer epoch's snapshot before this window finishes.
        controls.set_control("second", 2)
        _publish_snapshot(paths.session("second"), 88, OTHER)
        controls.set_control("second", 0)
        # Write into session_dir (must be a staging dir, not /sessions/second).
        _publish_snapshot(session_dir, min_generation + 1, EMAIL)
        return {"email": EMAIL, "generation": min_generation + 1}

    from starlette.testclient import TestClient

    from photos_login.app import build_app

    token = "t" * 40
    headers = {"Authorization": f"Bearer {token}"}
    lock = threading.Lock()
    runner = SignIn(paths, require_policy=False, sign_in=stale_sign_in, controls=controls)
    windows = Windows(runner, slots=1, lock=lock, lock_wait=0.2)
    windows.start_display = lambda login: None  # type: ignore[method-assign]
    windows.stop_display = lambda login: login.procs.clear()  # type: ignore[method-assign]
    keeper = Keeper(paths, lock, controls=controls, refresher=lambda **kw: {})
    app = build_app(windows, keeper, paths, lock, token=token, novnc_dir=Path("/nonexistent"), require_policy=False)
    with TestClient(app) as client:
        started = client.post(
            "/logins",
            json={"account": "second", "layout": "desktop", "email": None, "taken": []},
            headers=headers,
        )
        assert started.status_code == 201
        login_id = started.json()["id"]
        ended = {}
        for _ in range(200):
            ended = client.get(f"/logins/{login_id}", headers=headers).json()
            if ended.get("state") in ("connected", "failed", "cancelled", "expired"):
                break
            threading.Event().wait(0.01)
    assert ended["state"] == "failed"
    live_meta = json.loads((paths.session("second") / "meta.json").read_text(encoding="utf-8"))
    assert live_meta["generation"] == 88 and live_meta["email"] == OTHER


# -- 4. Thread-safe budgets/state & aggregate cap ---------------------------------------------------------------------


def test_midday_share_change_cannot_overspend_server_aggregate_daily_cap(tmp_path):
    settings = make_settings(tmp_path, daily_rpc_budget=10, daily_thumb_budget=6)
    accounts.add(settings, "second", rpc_budget=6, thumb_budget=4, email=OTHER)
    registry = server.Accounts.from_settings(settings)

    second = registry.get("second")
    default = registry.get(None)
    second.state.take("rpc", 6)
    second.state.take("thumb", 4)

    # Lower second's share mid-day: default's share rises to 9 RPC / 5 thumb,
    # but server aggregate cap (10 RPC / 6 thumb) allows only 4 RPC / 2 thumb more today.
    accounts.set_budget(settings, "second", rpc_budget=1, thumb_budget=1)
    default = registry.get(None)
    assert default.state.rpc_budget == 9
    default.state.take("rpc", 4)
    with pytest.raises(PhotosError) as caught:
        default.state.take("rpc", 1)
    assert caught.value.code == "budget_exhausted"

    default.state.take("thumb", 2)
    with pytest.raises(PhotosError) as caught:
        default.state.take("thumb", 1)
    assert caught.value.code == "budget_exhausted"

    # Aggregate spend survives restart.
    restarted = server.Accounts.from_settings(settings)
    with pytest.raises(PhotosError) as caught:
        restarted.get(None).state.take("rpc", 1)
    assert caught.value.code == "budget_exhausted"


def test_concurrent_state_take_and_dead_code_is_race_free(tmp_path):
    store = StateStore(tmp_path, rpc_budget=100, thumb_budget=100)
    errors: list[BaseException] = []
    successes = 0
    lock = threading.Lock()

    def taker():
        nonlocal successes
        for _ in range(30):
            try:
                store.take("rpc", 1)
                with lock:
                    successes += 1
            except PhotosError as exc:
                if exc.code != "budget_exhausted":
                    errors.append(exc)
            except BaseException as exc:
                errors.append(exc)

    def mutator():
        for i in range(1, 50):
            try:
                store.set_budgets(rpc_budget=100, thumb_budget=100)
                store.mark_dead(i, "session_expired")
                _ = store.dead_code(i)
            except BaseException as exc:
                errors.append(exc)

    threads = [threading.Thread(target=taker) for _ in range(5)] + [threading.Thread(target=mutator)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert successes == 100


def test_accounts_shares_is_stat_cached_and_invalidates_on_change(tmp_path, monkeypatch):
    settings = make_settings(tmp_path, daily_rpc_budget=100, daily_thumb_budget=50)
    accounts.add(settings, "second", rpc_budget=40, thumb_budget=20, email=OTHER)
    assert accounts.shares(settings) == {"second": (40, 20)}

    reads = 0
    real_read = accounts._read

    def counting_read(path):
        nonlocal reads
        reads += 1
        return real_read(path)

    monkeypatch.setattr(accounts, "_read", counting_read)
    assert accounts.shares(settings) == {"second": (40, 20)}
    assert reads == 0  # served from stat cache without re-reading account.json

    accounts.set_budget(settings, "second", rpc_budget=25, thumb_budget=15)
    assert accounts.shares(settings) == {"second": (25, 15)}
    assert reads >= 1


def test_legacy_to_checksum_upgrade_replaces_meta_before_cookies(tmp_path):
    """Upgrading from a legacy snapshot (no cookies_sha256) replaces meta.json first so a reader
    never pairs new cookies.txt with old metadata lacking a checksum."""
    target = tmp_path / "session"
    target.mkdir(mode=0o700)
    old_cookies = (SESSION_FIXTURE / "cookies.txt").read_text(encoding="utf-8")
    (target / "cookies.txt").write_text(old_cookies, encoding="utf-8")
    legacy_meta = json.loads((SESSION_FIXTURE / "meta.json").read_text(encoding="utf-8"))
    legacy_meta.pop("cookies_sha256", None)
    (target / "meta.json").write_text(json.dumps(legacy_meta), encoding="utf-8")

    # Stage a new snapshot with rotated cookies and cookies_sha256.
    staging = tmp_path / "staging"
    staging.mkdir(mode=0o700)
    new_cookies = old_cookies.replace("fake-sid-value", "upgraded-sid-value")
    (staging / "cookies.txt").write_text(new_cookies, encoding="utf-8")
    new_meta = {
        **legacy_meta,
        "generation": legacy_meta["generation"] + 1,
        "cookies_sha256": hashlib.sha256(new_cookies.encode("utf-8")).hexdigest(),
    }
    (staging / "meta.json").write_text(json.dumps(new_meta), encoding="utf-8")

    import photos_login.keeper as login_keeper

    order: list[str] = []
    real_write = login_keeper._write_private_bytes

    def track_write(path: Path, data: bytes) -> None:
        order.append(path.name)
        real_write(path, data)
        if len(order) == 1:
            # Step 0 sealed legacy meta.json in place (same generation, old cookies): valid for both old & new readers.
            sealed = read_snapshot(target)
            assert sealed.generation == legacy_meta["generation"]
            assert "fake-sid-value" in sealed.cookies.header_for("photos.google.com", "/")
        elif len(order) == 2:
            # Step 1 replaced cookies.txt before new meta.json: new reader MUST reject mismatch, and old reader
            # still sees generation N (never generation N+1 paired with old cookies).
            assert json.loads((target / "meta.json").read_text())["generation"] == legacy_meta["generation"]
            with pytest.raises(PhotosError) as caught:
                read_snapshot(target)
            assert caught.value.code == "session_unavailable"

    original_writer = login_keeper._write_private_bytes
    login_keeper._write_private_bytes = track_write
    try:
        login_keeper.publish_staged(staging, target)
    finally:
        login_keeper._write_private_bytes = original_writer

    assert order == ["meta.json", "cookies.txt", "meta.json"]
    loaded = read_snapshot(target)
    assert loaded.generation == legacy_meta["generation"] + 1
    assert "upgraded-sid-value" in loaded.cookies.header_for("photos.google.com", "/")

    # Subsequent update on an already-checksummed directory writes cookies.txt BEFORE meta.json so pre-1.2
    # readers never see generation N+2 paired with generation N+1 cookies.
    next_cookies = old_cookies.replace("fake-sid-value", "third-sid-value")
    (staging / "cookies.txt").write_text(next_cookies, encoding="utf-8")
    next_meta = {
        **legacy_meta,
        "generation": legacy_meta["generation"] + 2,
        "cookies_sha256": hashlib.sha256(next_cookies.encode("utf-8")).hexdigest(),
    }
    (staging / "meta.json").write_text(json.dumps(next_meta), encoding="utf-8")
    order2: list[str] = []

    def track_write2(path: Path, data: bytes) -> None:
        order2.append(path.name)
        real_write(path, data)
        if len(order2) == 1:
            assert json.loads((target / "meta.json").read_text())["generation"] == legacy_meta["generation"] + 1
            with pytest.raises(PhotosError) as caught:
                read_snapshot(target)
            assert caught.value.code == "session_unavailable"

    login_keeper._write_private_bytes = track_write2
    try:
        login_keeper.publish_staged(staging, target)
    finally:
        login_keeper._write_private_bytes = original_writer

    assert order2 == ["cookies.txt", "meta.json"]
    loaded2 = read_snapshot(target)
    assert loaded2.generation == legacy_meta["generation"] + 2
    assert "third-sid-value" in loaded2.cookies.header_for("photos.google.com", "/")


def test_publish_staged_refuses_incomplete_staging_dir(tmp_path):
    from photos_login.keeper import publish_staged

    staging = tmp_path / "incomplete"
    staging.mkdir(mode=0o700)
    target = tmp_path / "target"
    with pytest.raises(RuntimeError, match="incomplete"):
        publish_staged(staging, target)
    assert not target.exists()


def test_aggregate_budget_seeds_existing_peer_spend_on_upgrade(tmp_path):
    settings = make_settings(tmp_path, daily_rpc_budget=10, daily_thumb_budget=10)
    accounts.add(settings, "second", rpc_budget=6, thumb_budget=6, email=OTHER)
    today = datetime.now(UTC).strftime("%Y-%m-%d")

    # Pre-upgrade state: default (share 4) spent 2, second spent 7 (total 9 of 10), no server_budget persisted yet.
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    (settings.state_dir / "state.json").write_text(
        json.dumps({"budget": {"day": today, "rpc": 2, "thumb": 0, "write": 0}})
    )
    second_dir = settings.state_dir / accounts.ACCOUNTS_DIR / "second"
    second_dir.mkdir(parents=True, exist_ok=True)
    (second_dir / "state.json").write_text(json.dumps({"budget": {"day": today, "rpc": 7, "thumb": 0, "write": 0}}))

    registry = Accounts.from_settings(settings)
    # Only 1 unit of server-wide budget should remain (10 - (2 + 7) = 1), even though default's own share has 2 left.
    registry.default.state.take("rpc", 1)
    with pytest.raises(PhotosError) as caught:
        registry.default.state.take("rpc", 1)
    assert caught.value.code == "budget_exhausted"


def test_aggregate_budget_midnight_rollover_preserves_seeded_across_restart(tmp_path):
    from conftest import Clock

    clock = Clock()
    default_dir = tmp_path / "state"
    second_dir = default_dir / accounts.ACCOUNTS_DIR / "second"

    default_state = StateStore(default_dir, rpc_budget=10, thumb_budget=10, clock=clock)
    default_state.set_server_budgets(rpc_budget=10, thumb_budget=10)
    default_state.seed_server_budget([second_dir])

    second_state = StateStore(second_dir, rpc_budget=10, thumb_budget=10, clock=clock, aggregate=default_state)

    # Roll past midnight to the next UTC day, then spend 5 peer RPCs against the 10-unit server cap.
    clock.now += 86_400
    second_state.take("rpc", 5)
    assert default_state.server_left("rpc") == 5

    # Restart on the same post-midnight day: seed_server_budget must NOT double-import peer spend.
    restarted_default = StateStore(default_dir, rpc_budget=10, thumb_budget=10, clock=clock)
    restarted_default.set_server_budgets(rpc_budget=10, thumb_budget=10)
    restarted_default.seed_server_budget([second_dir])
    assert restarted_default.server_left("rpc") == 5


def test_further_account_signin_preserves_and_enforces_attempt_epoch_through_app(tmp_path):
    from photos_login.app import start_params
    from photos_mcp.connect import ConnectFlow

    # 1. ConnectFlow._before_start must attach epoch for further accounts (not only default).
    settings = Settings.from_env(
        {
            "GOOGLE_PHOTOS_EXPECTED_EMAIL": EMAIL,
            "PHOTOS_SESSION_DIR": str(tmp_path / "session"),
            "PHOTOS_STATE_DIR": str(tmp_path / "state"),
            "PHOTOS_ACCOUNT_SESSIONS_DIR": str(tmp_path / "sessions"),
            "PHOTOS_DEFAULT_ACCOUNT": "main",
            "PHOTOS_PUBLIC_URL": "https://example.com/photos",
        }
    )
    accounts.add(settings, "second", rpc_budget=10, thumb_budget=10, email=OTHER)
    second = accounts.load(settings, "second")
    controls = BrowserStore(settings.state_dir / "connections")
    controls.claim_owner("second", "https://id.example.com", "owner-sub")
    controls.mark_account("second")
    controls.set_control("second", False)
    epoch_before, _ = controls.control("second")

    class DummyClient:
        def start(self, *args, **kwargs):  # pragma: no cover - not invoked directly
            raise AssertionError

    flow = ConnectFlow(
        settings,
        DummyClient(),
        revision=lambda acc: f"{acc.created_at}:{controls.control(acc.id)[0]}",
        controls=controls,
    )
    flow.create(second, signed_in=False)
    (link,) = flow.relay.links("second")
    assert flow._before_start(link) is None
    assert link.params["epoch"] == epoch_before

    # 2. photos_login.app.start_params must preserve valid epoch and reject malformed values.
    parse = start_params(require_policy=False)
    parsed = parse({"account": "second", "email": OTHER, "taken": [], "epoch": epoch_before})
    assert parsed["epoch"] == epoch_before
    with pytest.raises(ValueError, match="invalid"):
        parse({"account": "second", "email": OTHER, "taken": [], "epoch": "bad epoch"})

    # 3. End-to-end via build_app POST /logins: rotating epoch after start acceptance and before SignIn runs
    #    must fail the stale attempt without publishing.
    from starlette.testclient import TestClient

    from photos_login.app import build_app

    paths = Paths(profiles=tmp_path / "profiles", sessions=tmp_path / "login-sessions")
    called = False

    def fake_sign_in(**kw):
        nonlocal called
        called = True
        _publish_snapshot(kw["session_dir"], 1, OTHER)
        return {"email": OTHER, "generation": 1}

    gate = threading.Event()
    sign_in = SignIn(paths, require_policy=False, sign_in=fake_sign_in, controls=controls)

    def gated_runner(login):
        gate.wait(5)
        sign_in(login)

    lock = threading.Lock()
    windows = Windows(gated_runner, slots=1, lock=lock, lock_wait=0.2)
    windows.start_display = lambda login: None  # type: ignore[method-assign]
    windows.stop_display = lambda login: login.procs.clear()  # type: ignore[method-assign]
    keeper = Keeper(paths, lock, refresher=lambda **kw: {})
    token = "t" * 40
    auth = {"Authorization": f"Bearer {token}"}
    app = build_app(windows, keeper, paths, lock, token=token, novnc_dir=Path("/nonexistent"), require_policy=False)
    with TestClient(app) as client:
        started = client.post(
            "/logins",
            json={"account": "second", "layout": "desktop", "email": OTHER, "taken": [], "epoch": epoch_before},
            headers=auth,
        )
        assert started.status_code == 201, started.text
        login_id = started.json()["id"]
        # Rotate epoch while the accepted attempt is queued before SignIn runs.
        controls.set_control("second", True)
        gate.set()
        status = None
        for _ in range(500):
            body = client.get(f"/logins/{login_id}", headers=auth).json()
            if body.get("state") in ("connected", "failed", "cancelled", "expired"):
                status = body
                break
            threading.Event().wait(0.01)
    assert status is not None and status["state"] == "failed"
    assert not called
    assert not (paths.session("second") / "meta.json").exists()


def test_forget_removes_account_scoped_staging_and_refuses_partial_delete(tmp_path, monkeypatch):
    paths = Paths(profiles=tmp_path / "profiles", sessions=tmp_path / "sessions")
    crashed = paths.staging("second") / "run-crashed" / "second"
    crashed.mkdir(parents=True, mode=0o700)
    (crashed / "cookies.txt").write_text("stale-secret-cookie", encoding="utf-8")
    (crashed / "meta.json").write_text("{}", encoding="utf-8")
    other = paths.staging("third") / "run-live" / "third"
    other.mkdir(parents=True, mode=0o700)
    (other / "cookies.txt").write_text("other-cookie", encoding="utf-8")

    paths.forget("second")
    assert not paths.staging("second").exists()
    assert other.exists()  # other account's staging untouched

    # If deletion fails (e.g. permission error), forget must raise instead of confirming deletion.
    crashed.mkdir(parents=True, mode=0o700)
    (crashed / "cookies.txt").write_text("remaining-cookie", encoding="utf-8")
    monkeypatch.setattr(shutil, "rmtree", lambda p: (_ for _ in ()).throw(PermissionError("denied")))
    with pytest.raises(PermissionError):
        paths.forget("second")
    assert (crashed / "cookies.txt").exists()


@pytest.mark.parametrize("writer", ["keeper", "session_export", "maintenance"])
@pytest.mark.parametrize("failure_mode", ["missing_cookies", "unreadable_cookies", "invalid_utf8_meta"])
def test_legacy_seal_failure_never_publishes_mixed_pair(tmp_path, monkeypatch, writer, failure_mode):
    import photos_login.keeper as login_keeper
    from photos_maintenance.snapshot import SnapshotError, atomic_private_write
    from photos_mcp.session import Cookie

    target = tmp_path / f"target-{writer}-{failure_mode}"
    target.mkdir(mode=0o700)
    old_cookies_text = (SESSION_FIXTURE / "cookies.txt").read_text(encoding="utf-8")
    new_cookies_text = old_cookies_text.replace("fake-sid-value", "next-sid-value")
    legacy_meta = json.loads((SESSION_FIXTURE / "meta.json").read_text(encoding="utf-8"))
    legacy_meta.pop("cookies_sha256", None)
    if failure_mode == "invalid_utf8_meta":
        (target / "meta.json").write_bytes(b"\xff\xfe\x00not-utf8")
        (target / "cookies.txt").write_text(old_cookies_text, encoding="utf-8")
    else:
        (target / "meta.json").write_text(json.dumps(legacy_meta), encoding="utf-8")
    if failure_mode == "unreadable_cookies":
        (target / "cookies.txt").write_text(old_cookies_text, encoding="utf-8")
        real_read_bytes = Path.read_bytes

        def deny_read(self: Path) -> bytes:
            if self == target / "cookies.txt":
                raise PermissionError("unreadable cookies")
            return real_read_bytes(self)

        monkeypatch.setattr(Path, "read_bytes", deny_read)

    new_gen = legacy_meta["generation"] + 1
    cookies_written = False

    def assert_no_mixed_pair_mid_write() -> None:
        nonlocal cookies_written
        cookies_written = True
        with pytest.raises(PhotosError) as caught:
            read_snapshot(target)
        assert caught.value.code == "session_unavailable"

    if writer == "keeper":
        staging = tmp_path / f"stage-{failure_mode}"
        staging.mkdir(mode=0o700)
        (staging / "cookies.txt").write_text(new_cookies_text, encoding="utf-8")
        new_meta = {
            **legacy_meta,
            "generation": new_gen,
            "cookies_sha256": hashlib.sha256(new_cookies_text.encode("utf-8")).hexdigest(),
        }
        (staging / "meta.json").write_text(json.dumps(new_meta), encoding="utf-8")
        real_write = login_keeper._write_private_bytes

        def hooked(path: Path, data: bytes) -> None:
            real_write(path, data)
            if path.name == "cookies.txt":
                assert_no_mixed_pair_mid_write()

        monkeypatch.setattr(login_keeper, "_write_private_bytes", hooked)
        if failure_mode == "unreadable_cookies":
            with pytest.raises(PermissionError):
                login_keeper.publish_staged(staging, target)
            assert not cookies_written
            return
        login_keeper.publish_staged(staging, target)
    elif writer == "session_export":
        new_cookies = [
            Cookie("google.com", False, "/", True, 0, "SID", "next-sid-value"),
            Cookie("photos.google.com", True, "/", True, 0, "OSID", "next-osid-value"),
            Cookie("photos.fife.usercontent.google.com", True, "/", True, 0, "OSID", "next-fife-value"),
        ]
        new_meta = {**legacy_meta, "generation": new_gen}
        real_write = export._write_private

        def hooked_text(path: Path, text: str) -> None:
            real_write(path, text)
            if path.name == "cookies.txt":
                assert_no_mixed_pair_mid_write()

        monkeypatch.setattr(export, "_write_private", hooked_text)
        if failure_mode == "unreadable_cookies":
            with pytest.raises(PermissionError):
                export.publish(target, new_cookies, new_meta)
            assert not cookies_written
            return
        export.publish(target, new_cookies, new_meta)
    else:
        maint_cookies = [
            ExportCookie("google.com", False, "/", True, 0, "SID", "next-sid-value"),
            ExportCookie("photos.google.com", True, "/", True, 0, "OSID", "next-osid-value"),
            ExportCookie("photos.fife.usercontent.google.com", True, "/", True, 0, "OSID", "next-fife-value"),
        ]
        maint_meta = SnapshotMeta(
            generation=new_gen,
            email=EMAIL,
            user_agent=UA,
            chromium_major=149,
            verified_at=datetime(2026, 3, 14, 12, 0, tzinfo=UTC),
            headers=synthesise_templates(UA),
        )
        staging = stage_snapshot(target, maint_cookies, maint_meta)

        def hooked_maint(path: Path, data: bytes) -> None:
            atomic_private_write(path, data)
            if path.name == "cookies.txt":
                assert_no_mixed_pair_mid_write()

        if failure_mode == "unreadable_cookies":
            with pytest.raises(SnapshotError):
                publish_snapshot(target, staging, write=hooked_maint)
            assert not cookies_written
            return
        publish_snapshot(target, staging, write=hooked_maint)

    assert cookies_written
    loaded = read_snapshot(target)
    assert loaded.generation == new_gen
    assert "next-sid-value" in loaded.cookies.header_for("photos.google.com", "/")


def test_keeper_round_isolates_publish_failure_and_refreshes_other_accounts(tmp_path):
    from conftest import Clock

    from photos_login import keeper as keeper_mod
    from photos_login.profiles import ERROR
    from photos_mcp.connection_controls import ConnectionSuspended, PublicationGuard

    clock = Clock()
    paths = Paths(profiles=tmp_path / "profiles", sessions=tmp_path / "sessions")
    controls = BrowserStore(tmp_path / "controls")
    for acct, email in (("alpha", EMAIL), ("beta", OTHER)):
        controls.claim_owner(acct, "https://id.example.com", "owner-sub")
        controls.mark_account(acct)
        controls.set_control(acct, False)
        epoch = controls.control(acct)[0]
        with PublicationGuard(controls, acct).snapshot(epoch):
            paths.profile(acct).mkdir(parents=True, exist_ok=True)
            _publish_snapshot(paths.session(acct), 1, email)
        paths.record(acct, SIGNED_IN, email=email, generation=1, clock=clock)

    attempted: list[str] = []

    def refresher(*, profile, session_dir, email, min_generation):
        acct = session_dir.name
        attempted.append(acct)
        if acct == "alpha":
            # Return success metadata without writing staged files -> publish_staged raises RuntimeError.
            return {"email": email, "generation": min_generation + 1}
        _publish_snapshot(session_dir, min_generation + 1, email)
        return {"email": email, "generation": min_generation + 1}

    keeper = Keeper(paths, threading.Lock(), controls=controls, refresher=refresher, clock=clock)

    # Round 1: alpha fails publication (records ERROR, stays fail-closed), beta MUST still refresh!
    clock.now += keeper_mod.EVERY
    keeper.round()
    assert attempted == ["alpha", "beta"]
    assert paths.keeper("alpha")["state"] == ERROR
    assert paths.generation("alpha") == 1
    with pytest.raises(ConnectionSuspended), PublicationGuard(controls, "alpha").observe(controls.control("alpha")[0]):
        pass
    assert paths.keeper("beta")["state"] == SIGNED_IN and paths.generation("beta") == 2

    # Round 2: beta MUST refresh again without alpha's failure aborting the round.
    clock.now += keeper_mod.EVERY
    keeper.round()
    assert paths.generation("beta") == 3
    assert attempted == ["alpha", "beta", "alpha", "beta"]

    # Round 3: staging directory setup failure for alpha MUST record ERROR and still refresh beta.
    (paths.sessions / ".staging").mkdir(mode=0o700, exist_ok=True)
    paths.staging("alpha").write_text("not-a-directory", encoding="utf-8")
    clock.now += keeper_mod.EVERY
    keeper.round()
    assert paths.keeper("alpha")["state"] == ERROR
    assert paths.generation("beta") == 4


def test_keeper_round_isolates_due_errors_and_bool_checked_at(tmp_path, monkeypatch):
    from conftest import Clock

    from photos_login import keeper as keeper_mod
    from photos_mcp.connection_controls import PublicationGuard

    clock = Clock()
    paths = Paths(profiles=tmp_path / "profiles", sessions=tmp_path / "sessions")
    controls = BrowserStore(tmp_path / "controls")
    for acct, email in (("alpha", EMAIL), ("beta", OTHER)):
        controls.claim_owner(acct, "https://id.example.com", "owner-sub")
        controls.mark_account(acct)
        controls.set_control(acct, False)
        epoch = controls.control(acct)[0]
        with PublicationGuard(controls, acct).snapshot(epoch):
            paths.profile(acct).mkdir(parents=True, exist_ok=True)
            _publish_snapshot(paths.session(acct), 1, email)
        paths.record(acct, SIGNED_IN, email=email, generation=1, clock=clock)

    # Corrupt alpha's keeper.json with boolean checked_at: true -> due() treats as due instead of raising ValueError.
    alpha_keeper = paths.session("alpha") / "keeper.json"
    record = json.loads(alpha_keeper.read_text(encoding="utf-8"))
    record["checked_at"] = True
    alpha_keeper.write_text(json.dumps(record), encoding="utf-8")

    def refresher(*, profile, session_dir, email, min_generation):
        _publish_snapshot(session_dir, min_generation + 1, email)
        return {"email": email, "generation": min_generation + 1}

    keeper = Keeper(paths, threading.Lock(), controls=controls, refresher=refresher, clock=clock)
    assert keeper.due("alpha") is True

    # Round 1: alpha recovers from checked_at: true and beta refreshes cleanly.
    clock.now += keeper_mod.EVERY
    keeper.round()
    assert paths.generation("alpha") == 2 and paths.generation("beta") == 2

    # Rounds 2-3: even if due() raises unexpectedly for alpha, beta MUST still refresh across rounds.
    real_due = keeper.due

    def flaky_due(account: str) -> bool:
        if account == "alpha":
            raise ValueError("corrupt schedule")
        return real_due(account)

    monkeypatch.setattr(keeper, "due", flaky_due)
    for expected_beta in (3, 4):
        clock.now += keeper_mod.EVERY
        keeper.round()
        assert paths.generation("beta") == expected_beta


def test_session_export_writes_exact_hashed_bytes_in_binary_mode(tmp_path, monkeypatch):
    import os as os_mod

    modes: list[str] = []
    real_fdopen = os_mod.fdopen

    def spy_fdopen(fd, mode="r", *args, **kwargs):
        modes.append(mode)
        return real_fdopen(fd, mode, *args, **kwargs)

    monkeypatch.setattr(export.os, "fdopen", spy_fdopen)
    out_dir = tmp_path / "bin-snap"
    export.import_cookies(SESSION_FIXTURE / "cookies.txt", email=EMAIL, user_agent=UA, out_dir=out_dir)
    assert modes == ["wb", "wb"]
    written_cookies = (out_dir / "cookies.txt").read_bytes()
    assert b"\r\n" not in written_cookies
    written_meta = json.loads((out_dir / "meta.json").read_text(encoding="utf-8"))
    assert written_meta["cookies_sha256"] == hashlib.sha256(written_cookies).hexdigest()
    assert read_snapshot(out_dir).generation == 1
