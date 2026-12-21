"""Real OIDC validation, owner isolation and application-owned connection recovery."""

import time
from dataclasses import replace
from urllib.parse import urlsplit

import pytest
from connections_provider import Provider
from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.testclient import TestClient
from test_accounts import make_settings
from test_connect import FakeLogin, owner_post, wait_for

from photos_mcp import accounts
from photos_mcp.config import ConfigError
from photos_mcp.connections import Connections
from photos_mcp.connections_auth import ConnectionsConfig


def path(url):
    parsed = urlsplit(url)
    return parsed.path + ("?" + parsed.query if parsed.query else "")


@pytest.fixture
def system(tmp_path):
    settings = make_settings(
        tmp_path,
        PHOTOS_PUBLIC_URL="https://example.com",
        PHOTOS_LOGIN_URL="http://photos-mcp-login:8080",
        PHOTOS_LOGIN_TOKEN="fake-login-token" * 3,
    )
    accounts.add(settings, "first", rpc_budget=500, thumb_budget=100)
    accounts.add(settings, "second", rpc_budget=500, thumb_budget=100)
    config = ConnectionsConfig(
        "https://identity.example.com",
        "photos-ui",
        "https://example.com",
        {"subject-one": "first", "subject-two": "second"},
        "photos-users",
        tmp_path / "state",
    )
    provider, backend = Provider(), FakeLogin()
    portal = Connections(settings, backend, config, oidc_transport=provider.transport())
    app = Starlette(routes=[*portal.routes(), Mount("/connect", app=portal.viewer_app())])
    with TestClient(app, base_url="https://example.com", follow_redirects=False) as client:
        yield portal, provider, backend, client, settings


def sign_in(portal, provider, client, *, subject="subject-one", groups=None):
    start = client.get("/connections/login")
    callback = provider.authorize(start.headers["location"], subject, groups)
    return client.get(path(callback))


def start(client):
    response = owner_post(client, "/connections/start", headers={"origin": "https://example.com"})
    assert response.status_code == 303, response.text
    return path(response.headers["location"])


def test_oidc_pkce_server_side_state_and_owner_bound_mcp_links(system):
    portal, provider, backend, client, settings = system
    signed_out = client.get("/")
    assert signed_out.status_code == 303 and signed_out.headers["location"] == "/connections/login?automatic=1"
    signed_in = sign_in(portal, provider, client)
    assert signed_in.status_code == 303 and signed_in.headers["location"] == "/"
    home = client.get("/")
    assert "Example One" in home.text and "Sign-in needed" in home.text
    assert "Example Two" not in home.text
    assert "Your saved browser profile is kept" not in home.text
    cookies = str(client.cookies)
    assert all(secret not in cookies for secret in ["subject-one", "code_verifier", "fake-oidc-access-token"])
    link = portal.flow.create(accounts.load(settings, "first"), signed_in=False)
    page = client.get(path(link["url"]))
    assert page.status_code == 200 and '"autoStart": true' in page.text  # owner-bound: no intro to click through
    other = portal.flow.create(accounts.load(settings, "second"), signed_in=False)
    for suffix in ["", "/state", "/novnc/vnc.html"]:
        response = client.get(path(other["url"]) + suffix)
        assert response.status_code == 404 and "second" not in response.text
    for suffix in ["/start", "/cancel"]:
        assert client.post(path(other["url"]) + suffix, headers={"origin": "https://example.com"}).status_code == 404
    assert not backend.started


@pytest.mark.parametrize(
    "claims",
    [
        {"nonce": "wrong"},
        {"aud": "wrong-client"},
        {"iss": "https://wrong.example.com"},
        {"exp": 1},
        {"sub": "unbound-subject"},
        {"groups": []},
    ],
)
def test_forged_stale_or_unentitled_oidc_result_cannot_create_a_browser_session(system, claims):
    portal, provider, _, client, _ = system
    provider.tamper = claims
    assert sign_in(portal, provider, client).status_code == 403
    assert client.get("/connections/status").status_code == 401


def test_callback_replay_and_cross_browser_state_are_refused(system):
    portal, provider, _, client, _ = system
    response = client.get("/connections/login")
    callback = path(provider.authorize(response.headers["location"]))
    saved = dict(client.cookies)
    client.cookies.clear()
    assert client.get(callback).status_code == 403
    client.cookies.update(saved)
    assert client.get(callback).status_code == 303
    assert client.get(callback).status_code == 403


def test_forwarded_link_requires_login_and_wrong_person_cannot_claim_it(system):
    portal, provider, _, client, settings = system
    link = portal.flow.create(accounts.load(settings, "first"), signed_in=False)
    response = client.get(path(link["url"]))
    assert response.status_code == 303 and "/connections/login?" in response.headers["location"]
    assert sign_in(portal, provider, client, subject="subject-two").status_code == 303
    assert client.get(path(link["url"])).status_code == 404
    assert owner_post(client, "/connections/start", headers={"origin": "https://other.example.com"}).status_code == 403


def test_reload_reuses_attempt_and_logout_or_expiry_removes_access(system):
    portal, provider, backend, client, _ = system
    assert sign_in(portal, provider, client).status_code == 303
    link = start(client)
    origin = {"origin": "https://example.com"}
    assert client.post(link + "/start", headers=origin).status_code == 200
    assert len(backend.started) == 1
    assert client.get(link).status_code == 200
    assert len(backend.started) == 1
    assert client.post("/connections/logout", headers=origin).status_code == 200
    assert client.get(link + "/state").status_code == 404
    assert sign_in(portal, provider, client).status_code == 303
    portal.auth.store.clock = lambda: time.time() + portal.auth.config.session_max_age + 1
    assert client.get("/connections/status").status_code == 401


def test_disconnect_barrier_survives_restart_and_fences_old_completion(system):
    portal, provider, backend, client, settings = system
    assert sign_in(portal, provider, client).status_code == 303
    url = start(client)
    old = next(iter(portal.flow.relay._links.values()))
    backend.forget = lambda account: (_ for _ in ()).throw(RuntimeError("fake transport failure"))
    failed = owner_post(client, "/connections/disconnect", headers={"origin": "https://example.com"})
    assert failed.status_code == 503
    assert 'href="/"' in failed.text
    assert client.get("/").status_code == 200
    assert owner_post(client, "/connections/start", headers={"origin": "https://example.com"}).status_code == 409
    replacement = Connections(settings, backend, portal.config, oidc_transport=provider.transport())
    assert not replacement.account_allowed("first")
    assert portal.flow._ended(old, {"state": "connected", "email": "first@example.com"}) == "failed"
    assert accounts.load(settings, "first").email is None
    assert client.get(url + "/state").status_code == 404
    backend.forget = lambda account: None
    assert owner_post(client, "/connections/disconnect", headers={"origin": "https://example.com"}).status_code == 303
    assert client.get("/connections/status").json()["state"] == "disconnected"
    start(client)
    assert not portal.account_allowed("first")


def test_auth_config_and_return_destinations_fail_closed(system):
    from photos_mcp.server import Accounts, create_server

    portal, provider, backend, client, settings = system
    with pytest.raises(ConfigError):
        ConnectionsConfig.from_env("https://example.com", portal.config.state_dir, {})
    with pytest.raises(ConfigError):
        replace(portal.config, issuer="http://identity.example.com")
    with pytest.raises(ConfigError, match="Photos state directory"):
        create_server(
            Accounts.from_settings(settings, login=backend),
            connections=replace(portal.config, state_dir=settings.state_dir / "different"),
        )
    response = client.get("/connections/login?next=https://other.example.com")
    assert client.get(path(provider.authorize(response.headers["location"]))).headers["location"] == "/"


def test_signed_administrator_claim_maps_existing_account_without_a_second_directory(system):
    portal, provider, backend, client, settings = system
    config = replace(portal.config, bindings={}, account_claim="account_alias")
    mapped = Connections(settings, backend, config, oidc_transport=provider.transport())
    app = Starlette(routes=mapped.routes())
    with TestClient(app, base_url="https://example.com", follow_redirects=False) as browser:
        provider.tamper = {"account_alias": "first"}
        assert sign_in(mapped, provider, browser).status_code == 303
        assert "Example One" in browser.get("/").text
        assert owner_post(browser, "/connections/start", headers={"origin": "https://example.com"}).status_code == 303
        provider.tamper = {"account_alias": "../second"}
        assert sign_in(mapped, provider, browser).status_code == 403
        assert browser.get("/connections/status").status_code == 401


def test_browser_identity_never_comes_from_proxy_headers(system):
    portal, provider, _, client, settings = system
    link = portal.flow.create(accounts.load(settings, "first"), signed_in=False)
    headers = {"X-Test-Account": "first", "X-Forwarded-User": "subject-one", "origin": "https://example.com"}
    assert client.get("/connections/status", headers=headers).status_code == 401
    assert client.post(path(link["url"]) + "/start", headers=headers).status_code == 404


def test_prefixed_proxy_login_preserves_only_the_owner_attempt_destination(system):
    portal, provider, backend, _, settings = system
    config = replace(portal.config, public_url="https://example.com/photos")
    settings = replace(settings, public_url=config.public_url)
    prefixed = Connections(settings, backend, config, oidc_transport=provider.transport())
    # The proxy strips /photos before forwarding; the browser retains that external prefix.
    app = Starlette(routes=[*prefixed.routes(), Mount("/connect", app=prefixed.viewer_app())])
    with TestClient(app, base_url="https://example.com", follow_redirects=False) as browser:
        link = prefixed.flow.create(accounts.load(settings, "first"), signed_in=False)
        external = path(link["url"])
        redirect = browser.get(external.removeprefix("/photos"))
        assert redirect.status_code == 303
        response = browser.get(redirect.headers["location"].removeprefix("/photos"))
        callback = path(provider.authorize(response.headers["location"]))
        done = browser.get(callback.removeprefix("/photos"))
        assert done.status_code == 303 and done.headers["location"] == external
        assert browser.get(external.removeprefix("/photos")).status_code == 200


def test_sign_in_links_require_oidc_configuration_at_startup(system, monkeypatch):
    from photos_mcp.server import create_server

    _, _, _, _, settings = system
    for name in ("ISSUER", "CLIENT_ID", "GROUP", "BINDINGS_FILE", "ACCOUNT_CLAIM"):
        monkeypatch.delenv("PHOTOS_CONNECTIONS_" + name, raising=False)
    with pytest.raises(ConfigError, match="Configure Photos connections"):
        from photos_mcp.server import Accounts

        create_server(Accounts.from_settings(settings))


def test_returning_home_resumes_one_attempt_and_refreshes_during_save(system):
    portal, provider, backend, client, _ = system
    assert sign_in(portal, provider, client).status_code == 303
    url = start(client)
    home = client.get("/")
    assert "Sign-in in progress" in home.text and "Continue sign-in" in home.text
    assert url in home.text and "data-refresh" in home.text and "refresh" not in home.headers
    origin = {"origin": "https://example.com"}
    client.post(url + "/start", headers=origin)
    attempt = next(iter(portal.flow.relay._links.values()))
    backend.states[attempt.window_id]["state"] = "saving"
    client.get(url + "/state")
    home = client.get("/")
    assert "Saving connection" in home.text and "Continue sign-in" not in home.text
    assert "data-refresh" in home.text and "refresh" not in home.headers and len(backend.started) == 1


def test_disconnect_blocks_the_mcp_account_registry_even_with_a_saved_snapshot(system):
    from test_accounts import publish

    from photos_mcp.errors import PhotosError
    from photos_mcp.server import Accounts, create_server

    portal, provider, backend, client, settings = system
    publish(settings, "first", "first@example.com")
    assert accounts.bind_email(settings, "first", "first@example.com")
    registry = Accounts.from_settings(settings, login=backend)
    create_server(registry, connections=portal.config)
    assert registry.get("first").account.id == "first"
    assert sign_in(portal, provider, client).status_code == 303
    backend.forget = lambda account: (_ for _ in ()).throw(RuntimeError("fake uncertain delete"))
    assert owner_post(client, "/connections/disconnect", headers={"origin": "https://example.com"}).status_code == 503
    with pytest.raises(PhotosError, match="connection_disconnected"):
        registry.get("first")
    assert registry.get("second").account.id == "second"
    # Removing the browser configuration must not turn a saved disconnect into access.
    reader_only = replace(settings, public_url=None, login_url=None, login_token=None)
    after_restart = Accounts.from_settings(reader_only)
    create_server(after_restart)
    with pytest.raises(PhotosError, match="connection_disconnected"):
        after_restart.get("first")
    assert after_restart.get("second").account.id == "second"


def test_default_owner_can_reconnect_without_changing_native_identity_or_storage(system):
    from test_accounts import write_meta_default

    portal, provider, backend, _, settings = system
    settings.session_dir.mkdir(exist_ok=True)
    write_meta_default(settings.session_dir)
    config = replace(portal.config, bindings={"subject-one": settings.default_account})
    managed = Connections(settings, backend, config, oidc_transport=provider.transport())
    app = Starlette(routes=[*managed.routes(), Mount("/connect", app=managed.viewer_app())])
    with TestClient(app, base_url="https://example.com", follow_redirects=False) as browser:
        assert sign_in(managed, provider, browser).status_code == 303
        home = browser.get("/")
        assert "Connection needs attention" in home.text
        assert 'action="/connections/start"' in home.text and "Reconnect" in home.text
        entry = start(browser)
        assert browser.post(entry + "/start", headers={"origin": "https://example.com"}).status_code == 200
        assert backend.started[-1]["account"] == settings.default_account
        assert backend.started[-1]["email"] == settings.expected_email
        assert settings.expected_email not in backend.started[-1]["taken"]
        link = next(iter(managed.flow.relay._links.values()))
        # A relay response cannot activate the retained native account.
        assert managed.flow._bind(link, settings.expected_email) == "failed"
        from photos_mcp.connection_controls import PublicationGuard

        epoch = managed.auth.store.control(settings.default_account)[0]
        with PublicationGuard(managed.auth.store, settings.default_account).snapshot(epoch, activate=True):
            pass  # native promotion itself is covered by test_default_recovery
        assert managed.flow._bind(link, settings.expected_email) == "connected"
        assert managed.flow._bind(link, "different@example.com") == "in_use"
        assert (
            owner_post(browser, "/connections/disconnect", headers={"origin": "https://example.com"}).status_code == 303
        )
        assert not managed.account_allowed(settings.default_account)
        assert "browser profile is kept" in browser.get("/").text
        assert owner_post(browser, "/connections/start", headers={"origin": "https://example.com"}).status_code == 303
        assert not managed.account_allowed(settings.default_account)
        assert (settings.session_dir / "meta.json").exists()
        assert not accounts.load(settings, settings.default_account).linked
        assert not (settings.state_dir / "accounts" / settings.default_account).exists()


def test_account_alias_reassignment_does_not_transfer_a_pinned_owner(system):
    portal, provider, _, client, _ = system
    assert sign_in(portal, provider, client).status_code == 303
    start(client)
    assert portal.auth.store.owner("first") == (portal.config.issuer, "subject-one")
    portal.auth.bindings_config = replace(portal.config, bindings={"subject-two": "first"})
    assert sign_in(portal, provider, client, subject="subject-two").status_code == 403
    assert client.get("/connections/status").status_code == 401


def test_lost_controls_database_is_not_silently_reinitialized(system):
    from photos_mcp.connections_auth import BrowserStore

    portal, provider, _, client, _ = system
    assert sign_in(portal, provider, client).status_code == 303
    assert owner_post(client, "/connections/disconnect", headers={"origin": "https://example.com"}).status_code == 303
    portal.auth.store.path.unlink()
    with pytest.raises(ConfigError, match="durable connection controls"):
        BrowserStore(portal.config.state_dir / "connections")


@pytest.mark.skipif(__import__("os").name != "posix", reason="Hosted account admission uses POSIX locks")
def test_disconnect_drains_admitted_operations_and_refuses_new_work(system):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from photos_mcp.connection_controls import ConnectionAdmission
    from photos_mcp.errors import PhotosError

    portal, provider, backend, client, settings = system
    sign_in(portal, provider, client)
    admission = ConnectionAdmission(portal.auth.store)
    entered, release = Event(), Event()

    def old_call():
        with admission.operation("first"):
            entered.set()
            assert release.wait(5)

    portal.drain = admission.drain
    with ThreadPoolExecutor(max_workers=2) as pool:
        old = pool.submit(old_call)
        assert entered.wait(5)

        # A timeout cannot reopen access or let the UI claim disconnection succeeded.
        def bounded_drain(account):
            admission.drain(account, timeout=0.02)

        portal.drain = bounded_drain
        try:
            assert (
                owner_post(client, "/connections/disconnect", headers={"origin": "https://example.com"}).status_code
                == 503
            )
            assert portal.auth.store.control("first")[1] == 2
            assert not backend.forgotten
            with pytest.raises(PhotosError, match="connection_disconnected"), admission.operation("first"):
                pytest.fail("A new provider operation was admitted")
        finally:
            release.set()
        old.result(timeout=5)
    portal.drain = admission.drain
    assert owner_post(client, "/connections/disconnect", headers={"origin": "https://example.com"}).status_code == 303
    assert backend.forgotten == ["first"]
    assert portal.auth.store.control("first")[1] == 1


def test_separate_browser_origin_preserves_data_link_origin(system):
    from dataclasses import replace

    portal, provider, backend, client, settings = system
    separate = Connections(settings, backend, replace(portal.config, public_url="https://connect.example.com"))
    link = separate.flow.create(accounts.load(settings, "first"), signed_in=False)
    assert link["url"].startswith("https://connect.example.com/connect/")
    assert settings.public_url == "https://example.com"


def test_concurrent_disconnect_cannot_delete_a_newer_owner_attempt(system):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    portal, provider, backend, client, settings = system
    sign_in(portal, provider, client)
    entered, release = Event(), Event()
    original = backend.forget

    def delayed_forget(account):
        entered.set()
        assert release.wait(5)
        original(account)

    backend.forget = delayed_forget
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(owner_post, client, "/connections/disconnect", headers={"origin": "https://example.com"})
        assert entered.wait(5)
        try:
            assert (
                owner_post(client, "/connections/disconnect", headers={"origin": "https://example.com"}).status_code
                == 409
            )
            assert (
                owner_post(client, "/connections/start", headers={"origin": "https://example.com"}).status_code == 409
            )
        finally:
            release.set()
        assert first.result(timeout=5).status_code == 303
    start(client)
    assert portal.auth.store.control("first")[1] == 1
    assert backend.forgotten == ["first"]


def test_lost_controls_and_dangling_location_marker_refuse_reader_without_ui(system):
    import shutil

    from photos_mcp.config import ConfigError
    from photos_mcp.server import Accounts

    portal, provider, backend, client, settings = system
    marker = settings.state_dir / "connections-controls-initialized"
    shutil.rmtree(settings.state_dir / "connections")
    marker.unlink()
    marker.symlink_to(settings.state_dir / "missing-marker")
    with pytest.raises(ConfigError, match="controls"):
        Accounts.from_settings(settings)


def test_delayed_owner_forms_cannot_override_newer_disconnect_or_start(system):
    portal, provider, backend, client, settings = system
    sign_in(portal, provider, client)
    old = portal.auth.store.control("first")[0]
    assert owner_post(client, "/connections/disconnect", headers={"origin": "https://example.com"}).status_code == 303
    disconnected = portal.auth.store.control("first")
    stale = owner_post(client, "/connections/start", data={"revision": old}, headers={"origin": "https://example.com"})
    assert stale.status_code == 409
    assert 'href="/"' in stale.text
    current = client.get("/")
    assert current.status_code == 200
    assert f'name=revision value="{disconnected[0]}"' in current.text
    assert portal.auth.store.control("first") == disconnected
    start(client)
    new = portal.auth.store.control("first")
    assert (
        owner_post(
            client, "/connections/disconnect", data={"revision": old}, headers={"origin": "https://example.com"}
        ).status_code
        == 409
    )
    assert portal.auth.store.control("first") == new
    assert backend.forgotten == ["first"]


def test_repeated_origin_headers_do_not_authorize_owner_mutations(system):
    portal, provider, backend, client, settings = system
    sign_in(portal, provider, client)
    before = portal.auth.store.control("first")
    response = owner_post(
        client,
        "/connections/disconnect",
        headers=[("origin", "https://example.com"), ("origin", "https://other.example.com")],
    )
    assert response.status_code == 403
    assert portal.auth.store.control("first") == before
    assert not backend.forgotten


def test_default_recent_but_rejected_snapshot_offers_recovery_without_changing_budgets(system):
    import json
    from datetime import UTC, datetime

    from test_accounts import write_meta_default

    from photos_mcp.state import StateStore

    portal, _, _, _, settings = system
    settings.session_dir.mkdir()
    write_meta_default(settings.session_dir)
    meta = settings.session_dir / "meta.json"
    data = json.loads(meta.read_text())
    data["verified_at"] = datetime.now(UTC).isoformat()
    meta.write_text(json.dumps(data))
    state = StateStore(settings.state_dir, rpc_budget=3000, thumb_budget=2000)
    state.take("rpc")
    state.mark_dead(7, "session_expired")
    saved = state.path.read_bytes()
    status = portal.status({"account": settings.default_account})
    assert status["state"] == "check_needed" and status["label"] == "Connection needs attention"
    assert state.path.read_bytes() == saved


def test_pending_native_publication_blocks_new_reader_and_owner_start_until_recovery(system):
    from photos_mcp.connection_controls import pending_path

    portal, provider, backend, client, _ = system
    sign_in(portal, provider, client)
    marker = pending_path(portal.auth.store, "first")
    marker.write_text('{"id":"synthetic-commit","phase":"prepared"}')
    assert not portal.account_allowed("first")
    assert client.get("/connections/status").json()["state"] == "saving"
    assert owner_post(client, "/connections/start", headers={"origin": "https://example.com"}).status_code == 409
    assert not backend.started


@pytest.mark.parametrize("hint", ["signed_out", "error"])
def test_native_health_fact_matches_generation_and_survives_same_generation_reconnect(system, hint):
    import json
    from datetime import UTC, datetime

    from test_accounts import write_meta_default

    portal, _, _, _, settings = system
    settings.session_dir.mkdir()
    write_meta_default(settings.session_dir)
    meta = settings.session_dir / "meta.json"
    data = json.loads(meta.read_text())
    data["verified_at"] = datetime.now(UTC).isoformat()
    meta.write_text(json.dumps(data))
    keeper = settings.session_dir / "keeper.json"
    keeper.write_text(json.dumps({"state": hint, "generation": 6}))
    person = {"account": settings.default_account}
    assert portal.status(person)["state"] == "connected"
    keeper.write_text(json.dumps({"state": hint, "generation": 7}))
    evidence = keeper.read_bytes()
    expected = "not_connected" if hint == "signed_out" else "check_needed"
    assert portal.status(person)["state"] == expected
    portal.auth.store.set_control(settings.default_account, 0)
    assert portal.status(person)["state"] == expected
    assert keeper.read_bytes() == evidence
    data["generation"] = 8
    meta.write_text(json.dumps(data))
    assert portal.status(person)["state"] == "connected"
    assert keeper.read_bytes() == evidence


def test_hosted_controls_require_explicit_initialization_after_directory_loss(tmp_path, monkeypatch):
    import shutil

    from photos_mcp.config import ConfigError
    from photos_mcp.connections_auth import BrowserStore

    folder = tmp_path / "controls"
    monkeypatch.setenv("CONNECTIONS_REQUIRE_CONTROLS", "1")
    with pytest.raises(ConfigError):
        BrowserStore(folder)
    control = BrowserStore(folder, require_existing=False)
    control.set_control("default", 1)
    shutil.rmtree(folder)
    folder.mkdir(mode=0o700)
    with pytest.raises(ConfigError):
        BrowserStore(folder)
    with pytest.raises(ConfigError):
        BrowserStore(folder, require_existing=False)


@pytest.mark.parametrize("table", ["controls", "owners"])
def test_missing_durable_tables_are_not_recreated_from_disposable_sessions(tmp_path, table):
    from photos_mcp.connections_auth import BrowserStore

    store = BrowserStore(tmp_path / "controls")
    store.claim_owner("default", "https://identity.example.com", "owner")
    store.set_control("default", 1)
    with store.db() as db:
        db.execute("DROP TABLE " + table)
    with pytest.raises(ConfigError, match="durable connection tables"):
        BrowserStore(tmp_path / "controls")


def test_missing_owned_control_row_does_not_clear_disconnect(tmp_path):
    from photos_mcp.connections_auth import BrowserStore

    store = BrowserStore(tmp_path / "controls")
    store.claim_owner("default", "https://identity.example.com", "owner")
    store.set_control("default", 1)
    with store.db() as db:
        db.execute("DELETE FROM controls WHERE account=?", ("default",))
    with pytest.raises(ConfigError, match="durable account control"):
        store.control("default")
    with pytest.raises(ConfigError, match="durable account control"):
        store.claim_owner("default", "https://identity.example.com", "owner")


def test_missing_owner_row_cannot_transfer_an_adopted_account(tmp_path):
    from photos_mcp.connections_auth import BrowserStore

    store = BrowserStore(tmp_path / "controls")
    store.claim_owner("default", "https://identity.example.com", "owner")
    with store.db() as db:
        db.execute("DELETE FROM owners WHERE account=?", ("default",))
    for current in (store, BrowserStore(tmp_path / "controls")):
        with pytest.raises(ConfigError, match="durable account owner"):
            current.owner("default")
        with pytest.raises(ConfigError, match="durable account owner"):
            current.control("default")
        with pytest.raises(ConfigError, match="durable account owner"):
            current.claim_owner("default", "https://identity.example.com", "replacement")


def test_required_reader_cannot_ignore_replacement_of_the_whole_state_root(tmp_path, monkeypatch):
    from photos_mcp.config import Settings
    from photos_mcp.server import Accounts

    monkeypatch.setenv("CONNECTIONS_REQUIRE_CONTROLS", "1")
    with pytest.raises(ConfigError, match="durable connection controls"):
        Accounts(object(), Settings(expected_email="owner@example.com", state_dir=tmp_path / "new-state"))


@pytest.mark.parametrize("ending", ["cancelled", "expired", "failed"])
def test_abandoned_reconnect_keeps_saved_credentials_refused(system, ending):
    from test_accounts import publish

    from photos_mcp.errors import PhotosError
    from photos_mcp.server import Accounts, create_server

    portal, provider, backend, client, settings = system
    publish(settings, "first", "first@example.com")
    accounts.bind_email(settings, "first", "first@example.com")
    assert sign_in(portal, provider, client).status_code == 303
    assert owner_post(client, "/connections/disconnect", headers={"origin": "https://example.com"}).status_code == 303
    previous = portal.auth.store.control("first")[0]
    url = start(client)
    epoch, suspended = portal.auth.store.control("first")
    assert epoch != previous and suspended == 1
    assert client.get("/connections/status").json()["state"] == "connecting"
    assert client.post(url + "/start", headers={"origin": "https://example.com"}).status_code == 200
    attempt = next(link for link in portal.flow.relay.links("first") if link.url.endswith(url))
    backend.end(attempt.window_id, ending)
    wait_for(lambda: client.get(url + "/state").json()["state"] not in ("starting", "waiting", "saving"))
    assert portal.auth.store.control("first") == (epoch, 1)
    assert not portal.account_allowed("first")
    registry = Accounts.from_settings(settings, login=backend)
    create_server(registry, connections=portal.config)
    with pytest.raises(PhotosError, match="connection_disconnected"):
        registry.get("first")


def test_verified_further_account_result_activates_only_its_current_epoch(system):
    portal, provider, backend, client, settings = system
    assert sign_in(portal, provider, client).status_code == 303
    url = start(client)
    epoch = portal.auth.store.control("first")[0]
    assert not portal.account_allowed("first")
    assert client.post(url + "/start", headers={"origin": "https://example.com"}).status_code == 200
    attempt = next(link for link in portal.flow.relay.links("first") if link.url.endswith(url))
    backend.end(attempt.window_id, "connected", "first@example.com")
    wait_for(lambda: client.get(url + "/state").json()["state"] == "connected")
    assert portal.auth.store.control("first") == (epoch, 0)
    assert portal.account_allowed("first")
    assert accounts.load(settings, "first").email == "first@example.com"
    portal.auth.store.set_control("first", 1)
    replacement = portal.auth.store.control("first")
    assert portal.flow._bind(attempt, "first@example.com") == "failed"
    assert portal.auth.store.control("first") == replacement


def test_failed_attempt_creation_does_not_open_admission(system, monkeypatch):
    from photos_mcp.errors import PhotosError

    portal, provider, _, client, _ = system
    assert sign_in(portal, provider, client).status_code == 303
    portal.auth.store.set_control("first", 1)

    def limited(*args, **kwargs):
        raise PhotosError("connect_limited")

    monkeypatch.setattr(portal.flow, "create", limited)
    assert owner_post(client, "/connections/start", headers={"origin": "https://example.com"}).status_code == 429
    assert not portal.account_allowed("first")


def test_recovery_required_has_fixed_owner_api_failure(system):
    from signin_window.state import atomic_private_write

    from photos_mcp.connection_controls import recovery_path

    portal, provider, backend, client, _ = system
    assert sign_in(portal, provider, client).status_code == 303
    atomic_private_write(recovery_path(portal.auth.store, "first"), b"recovery_required\n")
    assert client.get("/connections/status").json()["state"] == "recovery_required"
    response = owner_post(client, "/connections/start", headers={"origin": "https://example.com"})
    assert response.status_code == 503 and response.json() == {"error": "recovery_required"}
    assert not portal.account_allowed("first") and not backend.started


def test_rejected_binding_forgets_after_releasing_authority_transaction(system):
    portal, provider, backend, client, settings = system
    assert sign_in(portal, provider, client).status_code == 303
    url = start(client)
    attempt = next(link for link in portal.flow.relay.links("first") if link.url.endswith(url))
    assert accounts.bind_email(settings, "second", "claimed@example.com")
    forgotten = []

    def forget(account):
        # A keeper must be able to finish its status transaction before forget
        # takes its browser lock. Holding this database here would deadlock them.
        with portal.auth.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
        forgotten.append(account)

    backend.forget = forget
    assert portal.flow._bind(attempt, "claimed@example.com") == "in_use"
    assert forgotten == ["first"]
    assert portal.auth.store.control("first")[1] == 1


def test_start_new_sign_in_shows_view_layout_preserves_window_on_429_and_fences_stuck_teardown(system):
    portal, provider, backend, client, _ = system
    assert sign_in(portal, provider, client).status_code == 303
    origin = {"origin": "https://example.com"}
    first_path = start(client)
    assert client.post(first_path + "/start", json={"layout": "phone"}, headers=origin).status_code == 200
    page = client.get("/").text
    assert "Sign-in in progress (mobile view)" in page
    assert "Continue sign-in" in page
    assert "Start new sign-in" in page

    # Exhaust rate limit: 429 preserves active window and control epoch.
    before_control = portal.auth.store.control("first")
    portal.flow.relay.links_per_hour = 1
    assert owner_post(client, "/connections/start", headers=origin).status_code == 429
    assert portal.auth.store.control("first") == before_control
    assert client.get(first_path + "/state").json()["state"] in ("starting", "waiting")
    portal.flow.relay.links_per_hour = 6

    # Stuck backend teardown returns 409, keeps control, and closes replacement.
    orig_close = backend.close
    backend.close = lambda login_id, *, cancel_only=False: backend.closed.append("stuck")
    assert owner_post(client, "/connections/start", headers=origin).status_code == 409
    assert portal.auth.store.control("first") == before_control
    assert owner_post(client, "/connections/start", headers=origin).status_code == 409
    backend.close = orig_close
    rec_path = start(client)
    assert client.post(rec_path + "/start", headers=origin).status_code == 200
    active_link = portal.flow.relay.links("first")[-1]
    active_link.state = "saving"
    assert owner_post(client, "/connections/start", headers=origin).status_code == 409
    assert "Saving connection" in client.get("/").text


def test_connection_page_renders_kit_states_accounts_escaping_and_suite_switcher(system, monkeypatch):
    import json
    from datetime import UTC, datetime

    from signin_window.state import atomic_private_write
    from test_accounts import publish

    from photos_mcp.connection_controls import recovery_path

    portal, provider, backend, client, settings = system
    assert sign_in(portal, provider, client).status_code == 303

    # Without SIGNIN_WINDOW_SUITE, no app switcher is rendered.
    not_connected = client.get("/")
    assert not_connected.status_code == 200
    assert 'class="suite-switch"' not in not_connected.text
    assert '<section class="panel hero">' in not_connected.text
    assert '<span class="badge warn">Sign-in needed</span>' in not_connected.text
    assert '<ol class="steps">' in not_connected.text
    assert '<form method=post action="/connections/start">' in not_connected.text
    assert '<form method=post action="/connections/logout">' in not_connected.text
    assert '<details class="manage">' in not_connected.text

    # Connected state shows the masked Google account prominently in hero and facts.
    publish(settings, "first", "first@example.com")
    assert accounts.bind_email(settings, "first", "first@example.com")
    meta = accounts.load(settings, "first").session_dir / "meta.json"
    data = json.loads(meta.read_text())
    data["verified_at"] = datetime.now(UTC).isoformat()
    meta.write_text(json.dumps(data))
    connected = client.get("/")
    assert '<span class="badge ok">Connected</span>' in connected.text
    assert "f•••@example.com" in connected.text
    assert '<dl class="facts">' in connected.text
    assert "<dt>Google account</dt><dd>f•••@example.com</dd>" in connected.text
    assert "Reconnect" in connected.text
    assert '<details class="manage">' in connected.text

    # Wrong-account state makes both expected and signed-in Google accounts obvious.
    data["email"] = "other@example.com"
    meta.write_text(json.dumps(data))
    wrong = client.get("/")
    assert '<span class="badge bad">Wrong account</span>' in wrong.text
    assert "Sign in with f•••@example.com" in wrong.text
    assert "<dt>Expected Google account</dt><dd>f•••@example.com</dd>" in wrong.text
    assert "<dt>Signed in as</dt><dd>o•••@example.com</dd>" in wrong.text
    assert '<form method=post action="/connections/start">' in wrong.text

    # Check-needed state uses warn badge and primary Reconnect action.
    data["email"] = "first@example.com"
    data["verified_at"] = "2020-01-01T00:00:00+00:00"
    meta.write_text(json.dumps(data))
    attention = client.get("/")
    assert '<span class="badge warn">Attention needed</span>' in attention.text
    assert "f•••@example.com" in attention.text
    assert '<button class="primary">Reconnect</button>' in attention.text

    # Disconnecting (suspended == 2) uses warn badge and danger Finish disconnecting form.
    portal.auth.store.set_control("first", 2)
    disconnecting = client.get("/")
    assert '<span class="badge warn">Disconnecting</span>' in disconnecting.text
    assert '<form method=post action="/connections/disconnect">' in disconnecting.text
    assert '<button class="danger">Finish disconnecting</button>' in disconnecting.text

    # Disconnected (suspended == 1) uses neutral badge and primary Connect form without disconnect disclosure.
    portal.auth.store.set_control("first", 1)
    disconnected = client.get("/")
    assert '<span class="badge">Disconnected</span>' in disconnected.text
    assert '<form method=post action="/connections/start">' in disconnected.text
    assert '<details class="manage">' not in disconnected.text

    # Recovery required uses bad badge.
    marker = recovery_path(portal.auth.store, "first")
    atomic_private_write(marker, b"recovery_required\n")
    recovery = client.get("/")
    assert '<span class="badge bad">Recovery required</span>' in recovery.text
    marker.unlink()
    portal.auth.store.set_control("first", 0)

    # Suite directory enabled: switcher appears on signed-in home & notice, filtered by group; absent on 403 refusal.
    suite_json = json.dumps(
        {
            "name": "Connect",
            "apps": [
                {
                    "label": "Photos",
                    "url": "https://example.com/",
                    "section": "Accounts",
                    "description": "Google Photos library",
                    "groups": ["photos-users"],
                },
                {
                    "label": "Shop",
                    "url": "https://shop.example.com/",
                    "section": "Accounts",
                    "description": "Orders and basket",
                    "groups": ["photos-users"],
                },
                {
                    "label": "Admin",
                    "url": "https://admin.example.com/",
                    "section": "Workspaces",
                    "description": "Restricted",
                    "groups": ["other-group"],
                },
            ],
        }
    )
    monkeypatch.setenv("SIGNIN_WINDOW_SUITE", suite_json)
    suite_portal = Connections(settings, backend, portal.config, oidc_transport=provider.transport())
    suite_app = Starlette(routes=[*suite_portal.routes(), Mount("/connect", app=suite_portal.viewer_app())])
    with TestClient(suite_app, base_url="https://example.com", follow_redirects=False) as browser:
        provider.tamper = {"name": '<script>alert("xss")</script>'}
        assert sign_in(suite_portal, provider, browser).status_code == 303
        home = browser.get("/")
        assert home.status_code == 200
        assert 'class="suite-switch"' in home.text
        assert "https://shop.example.com/" in home.text
        assert "https://admin.example.com/" not in home.text
        assert '<script>alert("xss")</script>' not in home.text
        assert "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;" in home.text

        # Signed-in 409 notice carries the suite switcher and warn badge.
        stale = owner_post(
            browser, "/connections/start", data={"revision": "stale"}, headers={"origin": "https://example.com"}
        )
        assert stale.status_code == 409
        assert 'class="suite-switch"' in stale.text
        assert '<span class="badge warn">Action needed</span>' in stale.text

        # Unmapped 403 refusal clears session and omits the suite switcher.
        provider.tamper = {"sub": "unbound-subject"}
        refused = sign_in(suite_portal, provider, browser, subject="unbound-subject")
        assert refused.status_code == 403
        assert '<span class="badge bad">Access refused</span>' in refused.text
        assert 'class="suite-switch"' not in refused.text


def test_canonical_root_home_headers_legacy_redirects_and_prg_flows(system):
    from signin_window.oidc import PAGE_HEADERS

    portal, provider, backend, client, settings = system
    signed_out = client.get("/")
    assert signed_out.status_code == 303 and signed_out.headers["location"] == "/connections/login?automatic=1"
    for name, value in PAGE_HEADERS.items():
        assert signed_out.headers[name] == value

    for legacy in ("/connections", "/connections/"):
        redirect = client.get(legacy)
        assert redirect.status_code == 308
        assert redirect.headers["location"] == "/"
        assert redirect.headers["cache-control"] == "no-store"

    callback = sign_in(portal, provider, client)
    assert callback.status_code == 303 and callback.headers["location"] == "/"

    home = client.get("/")
    assert home.status_code == 200
    for name, value in PAGE_HEADERS.items():
        assert home.headers[name] == value

    disconnected = owner_post(client, "/connections/disconnect", headers={"origin": "https://example.com"})
    assert disconnected.status_code == 303 and disconnected.headers["location"] == "/"

    # Prefixed public URL keeps legacy redirects, callback, and PRG redirects on the prefixed root.
    prefixed_config = replace(portal.config, public_url="https://example.com/photos")
    prefixed_settings = replace(settings, public_url=prefixed_config.public_url)
    prefixed = Connections(prefixed_settings, backend, prefixed_config, oidc_transport=provider.transport())
    prefixed_app = Starlette(routes=[*prefixed.routes(), Mount("/connect", app=prefixed.viewer_app())])
    with TestClient(prefixed_app, base_url="https://example.com", follow_redirects=False) as browser:
        for legacy in ("/connections", "/connections/"):
            redirect = browser.get(legacy)
            assert redirect.status_code == 308
            assert redirect.headers["location"] == "/photos/"
            assert redirect.headers["cache-control"] == "no-store"
        login_res = browser.get("/connections/login")
        cb_path = path(provider.authorize(login_res.headers["location"])).removeprefix("/photos")
        cb_res = browser.get(cb_path)
        assert cb_res.status_code == 303 and cb_res.headers["location"] == "/photos/"
        prefixed_home = browser.get("/")
        assert prefixed_home.status_code == 200
        for name, value in PAGE_HEADERS.items():
            assert prefixed_home.headers[name] == value
        disc = owner_post(browser, "/connections/disconnect", headers={"origin": "https://example.com"})
        assert disc.status_code == 303 and disc.headers["location"] == "/photos/"
