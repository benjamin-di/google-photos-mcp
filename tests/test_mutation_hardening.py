"""Fail-first regression tests for mutation hardening, strict RPC/envelope validation, and connection-scoped cursors."""

from __future__ import annotations

import json

import pytest
from conftest import BATCH, PAGE, Clock, app_page, make_transport, ok, rpc_body, wrb
from test_albums import ALBUM, SHARED, Albums, key
from test_connection_binding import listing
from test_connection_binding import registry as registry
from test_delete import Library
from test_server import _call, run

from photos_mcp import rpc
from photos_mcp.cache import ThumbCache
from photos_mcp.client import PhotosService
from photos_mcp.connection_controls import PublicationGuard
from photos_mcp.cursors import CursorStore
from photos_mcp.errors import PhotosError
from photos_mcp.server import create_server
from photos_mcp.transport import RpcResult
from photos_mcp.vendor.gpwc import album_payloads, payloads


@pytest.fixture
def albums_google(state) -> Albums:
    return Albums(state)


@pytest.fixture
def albums_svc(albums_google, tmp_path, clock) -> PhotosService:
    return PhotosService(albums_google, ThumbCache(tmp_path / "cache", 1024 * 1024), CursorStore(), clock=clock)


@pytest.fixture
def delete_google(state) -> Library:
    return Library(state)


@pytest.fixture
def delete_svc(delete_google, tmp_path, clock) -> PhotosService:
    return PhotosService(delete_google, ThumbCache(tmp_path / "cache", 1024 * 1024), CursorStore(), clock=clock)


# Used by test_connection_binding.registry fixture.
google = albums_google
svc = albums_svc


# --- 1. Unconditional album-identity & page-shape validation on mutations -----------------


def test_non_conditional_album_remove_refuses_mismatched_album_identity(albums_svc, albums_google):
    other_album = "AF1QipOTHER" + "0" * 30
    original = albums_google.rpc

    def wrong_album(payloads_):
        results = original(payloads_)
        if payloads_[0].rpcid == "snAcKc":
            results[0].data[3][0] = other_album
        return results

    albums_google.rpc = wrong_album
    with pytest.raises(PhotosError) as caught:
        albums_svc.album_remove(ALBUM, [key(1)])
    assert caught.value.code == "schema_changed"
    assert caught.value.mutation == {"phase": "before_write", "definitely_unsent": True}
    assert albums_google.writes == []


def test_non_conditional_album_remove_scan_refuses_mismatched_album_identity(albums_svc, albums_google):
    other_album = "AF1QipOTHER" + "0" * 30
    original = albums_google.rpc
    snac_calls = 0

    def mismatch_on_scan(payloads_):
        nonlocal snac_calls
        results = original(payloads_)
        if payloads_[0].rpcid == "snAcKc":
            snac_calls += 1
            if snac_calls == 2:
                results[0].data[3][0] = other_album
        return results

    albums_google.rpc = mismatch_on_scan
    with pytest.raises(PhotosError) as caught:
        albums_svc.album_remove(ALBUM, [key(1)])
    assert caught.value.code == "schema_changed"
    assert caught.value.mutation == {"phase": "before_write", "definitely_unsent": True}
    assert albums_google.writes == []


def test_non_conditional_album_remove_readback_refuses_mismatched_album_identity(albums_svc, albums_google):
    other_album = "AF1QipOTHER" + "0" * 30
    original = albums_google.rpc

    def mismatch_after_write(payloads_):
        results = original(payloads_)
        if payloads_[0].rpcid == "snAcKc" and albums_google.writes:
            results[0].data[3][0] = other_album
        return results

    albums_google.rpc = mismatch_after_write
    with pytest.raises(PhotosError) as caught:
        albums_svc.album_remove(ALBUM, [key(1)])
    assert caught.value.code == "schema_changed"
    assert caught.value.mutation == {"phase": "read_back", "definitely_unsent": False}
    assert not caught.value.payload()["retryable"]
    assert len(albums_google.writes) == 1


def test_non_conditional_album_add_refuses_mismatched_preflight_album_identity(albums_svc, albums_google):
    other_album = "AF1QipOTHER" + "0" * 30
    original = albums_google.rpc

    def wrong_album(payloads_):
        results = original(payloads_)
        if payloads_[0].rpcid == "snAcKc":
            results[0].data[3][0] = other_album
        return results

    albums_google.rpc = wrong_album
    with pytest.raises(PhotosError) as caught:
        albums_svc.album_add(ALBUM, [key(7)])
    assert caught.value.code == "schema_changed"
    assert albums_google.writes == []


# --- 2. Post-write read-back failures return non-retryable outcome_unknown ----------------


@pytest.mark.parametrize(
    "mutator",
    ["album_create", "album_add", "album_add_shared", "album_delete", "trash", "restore"],
)
def test_post_write_readback_failure_is_non_retryable_outcome_unknown(delete_svc, delete_google, mutator):
    if mutator == "restore":
        delete_google.library.discard(key(4))
        delete_google.binned.append(key(4))

    original = delete_google.rpc

    def fail_after_write(payloads_):
        if delete_google.writes:
            raise PhotosError("upstream_error", log_detail="simulated post-write readback failure")
        return original(payloads_)

    delete_google.rpc = fail_after_write

    with pytest.raises(PhotosError) as caught:
        if mutator == "album_create":
            delete_svc.album_create("Synthetic Picks", [key(1)])
        elif mutator == "album_add":
            delete_svc.album_add(ALBUM, [key(7)])
        elif mutator == "album_add_shared":
            delete_svc.album_add_shared(SHARED, "Family", [key(8)])
        elif mutator == "album_delete":
            delete_svc.album_delete(ALBUM)
        elif mutator == "trash":
            delete_svc.trash([key(1)])
        elif mutator == "restore":
            delete_svc.restore([key(4)])

    assert len(delete_google.writes) >= 1
    assert caught.value.code == "outcome_unknown"
    assert caught.value.mutation is None
    payload = caught.value.payload()
    assert payload["code"] == "outcome_unknown"
    assert payload["retryable"] is False
    assert "mutation" not in payload


def test_post_write_readback_outcome_unknown_passes_through_server_verbatim(delete_svc, delete_google):
    original = delete_google.rpc

    def fail_after_write(payloads_):
        if delete_google.writes:
            raise PhotosError("upstream_error", log_detail="readback failed")
        return original(payloads_)

    delete_google.rpc = fail_after_write
    result = run(
        _call(
            create_server(delete_svc),
            "photos_album_add",
            {"album_id": ALBUM, "ids": [key(7)]},
            raise_on_error=False,
        )
    )
    assert result.is_error
    error = json.loads(result.content[0].text)["error"]
    assert error["code"] == "outcome_unknown"
    assert error["retryable"] is False
    assert "mutation" not in error


def test_album_remove_preserves_exact_at_mutation_phase_on_readback_upstream_error(albums_svc, albums_google):
    original = albums_google.rpc

    def fail_after_write(payloads_):
        if albums_google.writes:
            raise PhotosError("upstream_error", log_detail="readback failed")
        return original(payloads_)

    albums_google.rpc = fail_after_write
    with pytest.raises(PhotosError) as caught:
        albums_svc.album_remove(ALBUM, [key(1)])
    assert caught.value.code == "upstream_error"
    assert caught.value.mutation == {"phase": "read_back", "definitely_unsent": False}
    assert caught.value.payload()["retryable"] is False


def test_pre_write_upstream_error_stays_retryable(delete_svc, delete_google):
    def fail_before_write(_payloads):
        raise PhotosError("upstream_error", log_detail="preflight failed")

    delete_google.rpc = fail_before_write
    with pytest.raises(PhotosError) as caught:
        delete_svc.album_add(ALBUM, [key(7)])
    assert caught.value.code == "upstream_error"
    assert caught.value.mutation is None
    assert caught.value.payload()["retryable"] is True
    assert delete_google.writes == []


# --- 3. Strict trash parsing (never falsely confirm restore on malformed payload) ---------


@pytest.mark.parametrize(
    "malformed_trash",
    [
        [None, None],
        [{"unexpected": "container"}, None],
        ["unexpected", None],
        [[None, 5], None],
        [[[None, "missing-key"]], None],
        [[], 123],
    ],
)
def test_restore_readback_malformed_trash_payload_fails_closed(delete_svc, delete_google, malformed_trash):
    delete_google.library.discard(key(4))
    delete_google.binned.append(key(4))
    original = delete_google.rpc

    def bad_trash_after_write(payloads_):
        if payloads_[0].rpcid == "zy0IHe" and delete_google.writes:
            payloads_[0].payload_id = "generic"
            return [RpcResult("zy0IHe", "generic", malformed_trash)]
        return original(payloads_)

    delete_google.rpc = bad_trash_after_write
    with pytest.raises(PhotosError) as caught:
        delete_svc.restore([key(4)])
    assert len(delete_google.writes) == 1
    assert caught.value.code == "outcome_unknown"
    assert caught.value.payload()["retryable"] is False


@pytest.mark.parametrize("malformed_trash", [[None, None], [{"unexpected": 1}, None], [[None, 5], None], [[], 123]])
def test_restore_preflight_malformed_trash_payload_raises_schema_changed(delete_svc, delete_google, malformed_trash):
    def bad_trash(payloads_):
        payloads_[0].payload_id = "generic"
        return [RpcResult("zy0IHe", "generic", malformed_trash)]

    delete_google.rpc = bad_trash
    with pytest.raises(PhotosError) as caught:
        delete_svc.restore([key(4)])
    assert caught.value.code == "schema_changed"
    assert delete_google.writes == []


# --- 4. Explicit refusal of missing, duplicate, or mismatched wrb.fr envelopes ------------


def test_transport_refuses_missing_wrb_envelope_in_batch(tmp_path, clock):
    body = rpc_body(wrb("fDcn4b", [["ext"]], "1"))  # missing payload "2" (VrseUb)
    t, _ = make_transport(tmp_path, {PAGE: ok(app_page(), "text/html"), BATCH: ok(body)}, clock)
    with pytest.raises(PhotosError) as caught:
        t.rpc([payloads.GetItemInfoExt(key(1)), payloads.GetItemInfo(key(1))])
    assert caught.value.code == "schema_changed"


def test_transport_refuses_mixed_wrb_and_er_missing_envelope(tmp_path, clock):
    body = rpc_body(wrb("fDcn4b", [["ext"]], "1"), ["er", None, None, None, None, 400, None, None, None, 3])
    t, _ = make_transport(tmp_path, {PAGE: ok(app_page(), "text/html"), BATCH: ok(body)}, clock)
    with pytest.raises(PhotosError) as caught:
        t.rpc([payloads.GetItemInfoExt(key(1)), payloads.GetItemInfo(key(1))])
    assert caught.value.code == "schema_changed"


def test_transport_refuses_duplicate_wrb_envelope(tmp_path, clock):
    body = rpc_body(wrb("lcxiM", [[], None], "generic"), wrb("lcxiM", [[], None], "generic"))
    t, _ = make_transport(tmp_path, {PAGE: ok(app_page(), "text/html"), BATCH: ok(body)}, clock)
    with pytest.raises(PhotosError) as caught:
        t.rpc([payloads.GetLibraryPageByTakenDate(source="library", page_size=1)])
    assert caught.value.code == "schema_changed"


def test_transport_refuses_mismatched_rpcid_envelope(tmp_path, clock):
    body = rpc_body(wrb("EzkLib", [[], None], "generic"))
    t, _ = make_transport(tmp_path, {PAGE: ok(app_page(), "text/html"), BATCH: ok(body)}, clock)
    with pytest.raises(PhotosError) as caught:
        t.rpc([payloads.GetLibraryPageByTakenDate(source="library", page_size=1)])
    assert caught.value.code == "schema_changed"


def test_transport_refuses_mismatched_response_id_envelope(tmp_path, clock):
    body = rpc_body(wrb("lcxiM", [[], None], "99"))
    t, _ = make_transport(tmp_path, {PAGE: ok(app_page(), "text/html"), BATCH: ok(body)}, clock)
    with pytest.raises(PhotosError) as caught:
        t.rpc([payloads.GetLibraryPageByTakenDate(source="library", page_size=1)])
    assert caught.value.code == "schema_changed"


def test_transport_refuses_swapped_rpcids_in_batch(tmp_path, clock):
    body = rpc_body(wrb("VrseUb", [["info"]], "1"), wrb("fDcn4b", [["ext"]], "2"))
    t, _ = make_transport(tmp_path, {PAGE: ok(app_page(), "text/html"), BATCH: ok(body)}, clock)
    with pytest.raises(PhotosError) as caught:
        t.rpc([payloads.GetItemInfoExt(key(1)), payloads.GetItemInfo(key(1))])
    assert caught.value.code == "schema_changed"


def test_transport_write_refuses_duplicate_or_mismatched_envelope(tmp_path, clock):
    body = rpc_body(wrb("E1Cajb", [], "generic"))  # mismatched rpcid for RemoveItemsFromAlbum (ycV3Nd)
    t, _ = make_transport(tmp_path, {PAGE: ok(app_page(), "text/html"), BATCH: ok(body)}, clock)
    with pytest.raises(PhotosError) as caught:
        t.write([album_payloads.RemoveItemsFromAlbum([key(1)])])
    assert caught.value.code == "schema_changed"
    assert caught.value.mutation == {"phase": "write_attempted", "definitely_unsent": False}


# --- 5. Connection-scoped conditional cursors ---------------------------------------------


def test_conditional_cursor_cannot_be_reused_across_new_publication(registry):
    first = listing(registry)
    cursor = first["next_cursor"]
    token = first["connection_epoch"]
    assert cursor is not None

    # Same publication binding accepts the cursor.
    second = listing(registry, token=token, cursor=cursor)
    assert second["connection_epoch"] == token
    assert len(second["items"]) >= 1

    # A new accepted publication changes the connection binding.
    store = registry.admission.store
    epoch = store.control("main")[0]
    with PublicationGuard(store, "main").snapshot(epoch):
        pass

    # Replaying the old cursor against the new publication must fail with invalid_cursor.
    with pytest.raises(PhotosError) as caught:
        listing(registry, cursor=cursor)
    assert caught.value.code == "invalid_cursor"

    new_token = listing(registry)["connection_epoch"]
    assert new_token != token
    with pytest.raises(PhotosError) as caught:
        listing(registry, token=new_token, cursor=cursor)
    assert caught.value.code == "invalid_cursor"


def test_conditional_cursor_isolated_between_bindings_and_unconditional(albums_svc):
    view_a = albums_svc.fresh_view(connection_binding="binding-a")
    view_b = albums_svc.fresh_view(connection_binding="binding-b")
    page1 = view_a.list("album", ALBUM, limit=2)
    cursor_a = page1["next_cursor"]
    assert cursor_a is not None

    # Works under same binding.
    assert len(view_a.list("album", ALBUM, limit=2, cursor=cursor_a)["items"]) >= 1

    # Rejected under different binding and under unconditional service.
    with pytest.raises(PhotosError) as caught:
        view_b.list("album", ALBUM, limit=2, cursor=cursor_a)
    assert caught.value.code == "invalid_cursor"

    with pytest.raises(PhotosError) as caught:
        albums_svc.list("album", ALBUM, limit=2, cursor=cursor_a)
    assert caught.value.code == "invalid_cursor"


def test_album_delete_refuses_truncated_or_null_json_wrb_envelope(tmp_path, delete_svc, delete_google):
    # Truncated or malformed wrb.fr envelopes must raise schema_changed (never become None -> deleted: true).
    for idx, bad_envelope in enumerate(
        (
            ["wrb.fr", "snAcKc"],  # truncated (< 3 elements)
            ["wrb.fr", "snAcKc", None],  # truncated null-payload envelope (< 7 elements)
            ["wrb.fr", "snAcKc", "null", None, None, None, "generic"],  # JSON "null" string payload
            ["wrb.fr", "snAcKc", "", None, None, None, "generic"],  # empty string payload
        )
    ):
        sub = tmp_path / f"bad-{idx}"
        sub.mkdir()
        clock = Clock()
        routes = {
            PAGE: ok(app_page(), "text/html"),
            BATCH: ok(rpc_body(bad_envelope)),
        }
        transport, _ = make_transport(sub, routes, clock)
        with pytest.raises(PhotosError) as caught:
            transport.rpc([payloads.GetAlbumPage(ALBUM)])
        assert caught.value.code == "schema_changed"

    # End-to-end album_delete: missing read-back result (empty list) must raise outcome_unknown, not deleted: true.
    orig_rpc = delete_svc._t.rpc

    def drop_after_delete(reqs):
        if len(reqs) == 1 and reqs[0].rpcid == "snAcKc" and ALBUM not in delete_google.albums:
            return []  # truncated batch omitting the snAcKc result
        return orig_rpc(reqs)

    delete_svc._t.rpc = drop_after_delete
    with pytest.raises(PhotosError) as caught:
        delete_svc.album_delete(ALBUM)
    assert caught.value.code == "outcome_unknown"
    assert caught.value.payload()["retryable"] is False


def test_restore_returns_outcome_unknown_on_incomplete_trash_scan_or_truncated_page(delete_svc, delete_google):
    # Put one item in trash first.
    delete_google.library.discard(key(1))
    delete_google.binned.append(key(1))
    svc = delete_svc

    # Case 1: Trash read-back hits TRASH_SCAN_PAGES with non-empty continuation token -> outcome_unknown.
    orig_rpc = svc._t.rpc
    calls = 0

    def paginated_trash(reqs):
        nonlocal calls
        if len(reqs) == 1 and reqs[0].rpcid == "zy0IHe":
            calls += 1
            if calls == 1:
                return orig_rpc(reqs)  # pre-write scan finds the item
            # Post-write read-back: every page is empty but has a continuation token forever.
            return [RpcResult("zy0IHe", reqs[0].payload_id, [[], f"page-{calls}"])]
        return orig_rpc(reqs)

    svc._t.rpc = paginated_trash
    with pytest.raises(PhotosError) as caught:
        svc.restore([key(1)])
    assert caught.value.code == "outcome_unknown"
    assert caught.value.payload()["retryable"] is False

    # Case 2: Strict parse_library_page rejects truncated [[]] page (missing token slot).
    with pytest.raises(PhotosError) as caught2:
        rpc.parse_library_page([[]], strict=True)
    assert caught2.value.code == "schema_changed"

    # Case 3: Strict parse_library_page rejects invalid media IDs so restore never falsely reports restored: 1.
    delete_google.library.discard(key(2))
    delete_google.binned.append(key(2))
    calls = 0

    def invalid_id_trash(reqs):
        nonlocal calls
        if len(reqs) == 1 and reqs[0].rpcid == "zy0IHe":
            calls += 1
            if calls == 1:
                return orig_rpc(reqs)  # pre-write scan finds key(2)
            return [RpcResult("zy0IHe", reqs[0].payload_id, [[["invalid id"]], None])]
        return orig_rpc(reqs)

    svc._t.rpc = invalid_id_trash
    with pytest.raises(PhotosError) as caught3:
        svc.restore([key(2)])
    assert caught3.value.code == "outcome_unknown"
    assert caught3.value.payload()["retryable"] is False


def test_conditional_cursor_binding_survives_hash_in_state_dir(tmp_path, clock, albums_google):
    from photos_mcp.config import Settings
    from photos_mcp.connection_controls import ConnectionAdmission, PublicationGuard
    from photos_mcp.connections_auth import BrowserStore
    from photos_mcp.registry import Accounts

    root = tmp_path / "state#1"
    settings = Settings.from_env(
        {
            "GOOGLE_PHOTOS_EXPECTED_EMAIL": "owner@example.com",
            "PHOTOS_SESSION_DIR": str(tmp_path / "session"),
            "PHOTOS_STATE_DIR": str(root),
            "PHOTOS_DEFAULT_ACCOUNT": "main",
            "PHOTOS_DEFAULT_LOGIN_URL": "http://photos-mcp-login:8080",
        }
    )
    store = BrowserStore(root / "connections")
    store.claim_owner("main", "https://id.example.com", "owner-sub")
    store.mark_account("main")
    store.set_control("main", False)
    epoch = store.control("main")[0]
    with PublicationGuard(store, "main").snapshot(epoch):
        pass

    svc = PhotosService(albums_google, ThumbCache(tmp_path / "cache", 1024 * 1024), CursorStore(), clock=clock)
    reg = Accounts(svc, settings)
    reg.conditional_native_account = "main"
    reg.admission = ConnectionAdmission(store)

    page1 = reg.run(None, lambda s: s.list("album", ALBUM, limit=2), connection_listing=True)
    token1 = page1["connection_epoch"]
    cursor1 = page1["next_cursor"]
    assert token1 and cursor1

    # New publication rotates binding; cursor from token1 MUST be rejected even with '#' in state_dir.
    with PublicationGuard(store, "main").snapshot(epoch):
        pass
    page2 = reg.run(None, lambda s: s.list("album", ALBUM, limit=2), connection_listing=True)
    assert page2["connection_epoch"] != token1
    with pytest.raises(PhotosError) as caught:
        reg.run(
            None,
            lambda s: s.list("album", ALBUM, limit=2, cursor=cursor1),
            expected_connection=page2["connection_epoch"],
        )
    assert caught.value.code == "invalid_cursor"


def test_read_connection_binding_handles_relative_state_dir(tmp_path, monkeypatch, clock, albums_google):
    from pathlib import Path

    from photos_mcp.connection_controls import PublicationGuard
    from photos_mcp.connections_auth import BrowserStore
    from photos_mcp.state import StateStore

    monkeypatch.chdir(tmp_path)
    rel_state = Path("rel-state")
    store = BrowserStore(rel_state / "connections")
    store.claim_owner("main", "https://id.example.com", "owner-sub")
    store.mark_account("main")
    store.set_control("main", False)
    epoch = store.control("main")[0]
    with PublicationGuard(store, "main").snapshot(epoch):
        pass

    albums_google.state = StateStore(rel_state, rpc_budget=100, thumb_budget=100, clock=clock)
    svc = PhotosService(albums_google, ThumbCache(tmp_path / "cache", 1024 * 1024), CursorStore(), clock=clock)
    view = svc.fresh_view()
    assert view._connection_binding is not None and epoch in view._connection_binding
