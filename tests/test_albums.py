"""Album changes: create, add and remove send exactly the album RPCs, read the outcome back from the album, count
against the daily write budget and the audit log; a removal touches only the ids the album's own listing holds; the
transport never repeats a change that may have reached Google."""

from __future__ import annotations

import json

import pytest
from conftest import BATCH, PAGE, FakeTransport, all_fixtures, app_page, make_transport, status

from photos_mcp.cache import ThumbCache
from photos_mcp.client import PhotosService
from photos_mcp.cursors import CursorStore
from photos_mcp.errors import PhotosError
from photos_mcp.vendor.gpwc import album_payloads, payloads

ALBUM, SHARED = "AF1QipALBUM" + "0" * 30, "AF1QipSHARED" + "0" * 29


def key(n: int) -> str:
    return f"AF1QipITEM{n:04d}" + "0" * 30


def record(k: str) -> list:
    return [k, ["https://photos.fife.usercontent.google.com/pw/FAKE", 100, 100], 1_700_000_000_000, "d", 0, 0]


def listed(title: str, *, shared: bool) -> list:
    """An album's metadata in the albums list, as recorded: a shared album's is longer and flagged."""
    if shared:
        return [None, title, [], 1, True, "AUTH", [], [], "x", None, "y"]
    return [None, title, [], 1, None, None, []]


class Albums(FakeTransport):
    """Two albums Google keeps: a private one and a shared one, pages of 3 items."""

    def __init__(self, state):
        super().__init__(state, all_fixtures())
        self.albums: dict[str, list[str]] = {ALBUM: [key(n) for n in range(1, 6)], SHARED: [key(9)]}
        self.titles = {ALBUM: "Trip", SHARED: "Family"}
        self.writes: list[list[tuple[str, list]]] = []
        self.fail_write: PhotosError | None = None
        self.album_lists = 0
        self.shared, self.unlisted = {SHARED}, set()
        self.odd: dict[str, list] = {}  # an album's metadata in a shape Google does not use today

    def rpc(self, payloads_):
        from photos_mcp.transport import RpcResult

        out = []
        for payload in payloads_:
            if payload.rpcid == "Z5xsfc":
                self.album_lists += 1
                payload.payload_id = "generic"
                records = [
                    [
                        k,
                        ["https://lh3.googleusercontent.com/FAKE"],
                        {"72930366": self.odd.get(k) or listed(t, shared=k in self.shared)},
                    ]
                    for k, t in self.titles.items()
                    if k not in self.unlisted
                ]
                return [RpcResult("Z5xsfc", "generic", [records, None])]
            if payload.rpcid != "snAcKc":
                return super().rpc(payloads_)
            album, page_id = payload.data[0], payload.data[1]
            items = self.albums[album]
            start = int(page_id or 0)
            meta = [None] * 22
            meta[0], meta[1], meta[21] = album, self.titles[album], len(items)
            # Live, every album page has members and an auth key, shared or not: neither tells.
            meta[9], meta[19] = [["owner"]], "AUTHKEY"
            nxt = str(start + 3) if start + 3 < len(items) else None
            payload.payload_id = "generic"
            out.append(RpcResult("snAcKc", "generic", [None, [record(k) for k in items[start : start + 3]], nxt, meta]))
        return out

    def write(self, payloads_):
        from photos_mcp.transport import RpcResult

        if self.fail_write:
            raise self.fail_write
        self.writes.append([(p.rpcid, p.data) for p in payloads_])
        results = []
        for index, p in enumerate(payloads_, start=1):
            p.payload_id = "generic" if len(payloads_) == 1 else str(index)
            if p.rpcid == "OXvT9d":
                new = "AF1QipNEW" + "0" * 32
                self.albums[new], self.titles[new] = [], p.data[0]
                results.append(RpcResult(p.rpcid, p.payload_id, [[new]]))
            elif p.rpcid == "E1Cajb":
                keys, album = p.data
                self.albums[album] += [k for k in keys if k not in self.albums[album]]
                results.append(RpcResult(p.rpcid, p.payload_id, []))
            elif p.rpcid == "laUYf":
                album, keys = p.data[0], [k[0][0] for k in p.data[1][2]]
                self.albums[album] += [k for k in keys if k not in self.albums[album]]
                results.append(RpcResult(p.rpcid, p.payload_id, []))
            elif p.rpcid == "ycV3Nd":
                for album in self.albums:
                    self.albums[album] = [k for k in self.albums[album] if k not in p.data[0]]
                results.append(RpcResult(p.rpcid, p.payload_id, []))
            elif p.rpcid == "LjmOue":
                album, keys = p.data[0][0], p.data[1][0]
                self.albums[album] = [k for k in self.albums[album] if k not in keys]
                results.append(RpcResult(p.rpcid, p.payload_id, []))
        return results


@pytest.fixture
def google(state) -> Albums:
    return Albums(state)


@pytest.fixture
def svc(google, tmp_path, clock) -> PhotosService:
    return PhotosService(google, ThumbCache(tmp_path / "cache", 1024 * 1024), CursorStore(), clock=clock)


def audit(svc) -> list[dict]:
    path = svc.state.path.parent / "audit.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_create_an_album_with_items(svc, google):
    result = svc.album_create("  Picks  ", [key(1), key(2)])
    new = result["album"]["id"]
    assert google.writes[0] == [("OXvT9d", ["Picks", None, 2])]
    assert google.writes[1] == [("E1Cajb", [[key(1), key(2)], new])]
    assert result["album"] == {"id": new, "url": f"https://photos.google.com/album/{new}", "title": "Picks",
                               "count": 2, "shared": False}  # fmt: skip
    assert google.album_lists == 0  # a new album is this account's own: no lookup
    assert result["created"] and result["added"] == 2
    assert [a["action"] for a in audit(svc)] == ["create", "created", "add"]
    assert svc.status()["budgets"]["write_left"] == 500 - 3
    for bad in ("", " ", "x" * 201):
        with pytest.raises(PhotosError):
            svc.album_create(bad)


def test_add_reads_the_outcome_back(svc, google):
    result = svc.album_add(ALBUM, [key(1), key(7)])  # key(1) is already in it
    # Whether the album is shared came from the albums list (its page has members and an auth key either way).
    assert google.writes[-1] == [("E1Cajb", [[key(1), key(7)], ALBUM])] and google.album_lists == 1
    assert result["requested"] == 2 and result["added"] == 1 and result["album"]["count"] == 6


def test_a_shared_album_takes_photos_only_through_its_own_tool(svc, google):
    with pytest.raises(PhotosError) as caught:
        svc.album_add(SHARED, [key(8)])
    error = caught.value.payload()
    assert error["code"] == "shared_album" and error["album"] == {"id": SHARED, "title": "Family", "count": 1}
    assert "photos_album_add_shared" in error["next_step"] and error["retryable"] is False
    with pytest.raises(PhotosError) as caught:  # the title the person approves must be the album's own
        svc.album_add_shared(SHARED, "Trip", [key(8)])
    assert caught.value.code == "invalid_argument"
    with pytest.raises(PhotosError) as caught:
        svc.album_add_shared(ALBUM, "Trip", [key(8)])
    assert caught.value.code == "invalid_argument" and google.writes == []
    assert svc.status()["budgets"]["write_left"] == 500
    shared = svc.album_add_shared(SHARED, "Family", [key(8)])
    assert google.writes == [[("laUYf", [SHARED, [2, None, [[[key(8)]]], None, None, None, [1]]])]]
    assert shared["album"]["shared"] is True and shared["added"] == 1


def test_an_album_shared_since_it_was_last_seen_is_noticed(svc, google):
    svc.albums()
    google.shared.add(ALBUM)  # the person shares it in the app
    with pytest.raises(PhotosError) as caught:
        svc.album_add(ALBUM, [key(8)])
    assert caught.value.code == "shared_album"
    with pytest.raises(PhotosError) as caught:
        svc.album_delete(ALBUM)
    assert caught.value.code == "invalid_argument" and google.writes == []


@pytest.mark.parametrize(
    "meta",
    [
        [None, "Family", [], 1, 1, "AUTH", [], [], "x", None, "y"],  # another kind of flag
        [None, "Family", [], 1, None, "AUTH", [], [], "x", None, "y"],  # the flag moved away
        [None, "Family", [], 1, None, "AUTH", []],
        [None, "Family", [], 1, None, None, [], ["member"]],
        [None, "Family", [], 1, {"8": True}],
        [None, "Family", [], 1],
        [None, "Family", [], 1, 0, None, []],  # a number, though Python calls 0 equal to False
        [None, "Family", [], 1, 0.0, None, []],
    ],
)
def test_an_album_whose_sharing_google_words_differently_is_never_taken_as_private(svc, google, caplog, meta):
    """Only what a private album looks like today counts as private; the rest is unknown and left alone."""
    google.odd[SHARED] = meta
    for change in (
        lambda: svc.album_add(SHARED, [key(8)]),
        lambda: svc.album_add_shared(SHARED, "Family", [key(8)]),
        lambda: svc.album_delete(SHARED),
        lambda: svc.album_remove(SHARED, [key(9)]),
        lambda: svc.private_album(SHARED),
    ):
        with pytest.raises(PhotosError) as caught:
            change()
        assert caught.value.code == "invalid_argument" and "cannot be told" in str(caught.value.payload())
    assert google.writes == [] and "sharing" in caplog.text and "Family" not in caplog.text
    shown = {album["title"]: album.get("shared") for album in svc.albums()["albums"]}
    assert shown == {"Trip": None, "Family": "unknown"}


def test_a_shared_album_that_left_the_list_gets_no_removal_meant_for_a_private_one(svc, google):
    svc.albums()
    google.unlisted.add(SHARED)
    with pytest.raises(PhotosError) as caught:
        svc.album_remove(SHARED, [key(9)])
    assert caught.value.code == "invalid_argument" and google.writes == []
    assert caught.value.mutation == {"phase": "before_write", "definitely_unsent": True}
    assert svc.status()["budgets"]["write_left"] == 500


def test_an_album_missing_from_the_list_is_never_taken_as_private(svc, google, clock):
    google.unlisted.add(ALBUM)
    for change in (
        lambda: svc.album_add(ALBUM, [key(8)]),
        lambda: svc.album_add_shared(ALBUM, "Trip", [key(8)]),
        lambda: svc.album_delete(ALBUM),
        lambda: svc.album_remove(ALBUM, [key(1)]),
    ):
        with pytest.raises(PhotosError) as caught:
            change()
        assert caught.value.code == "invalid_argument"
    assert google.writes == []
    # One this server made moments ago may not have reached Google's list yet; later that no longer explains it.
    new = svc.album_create("Picks")["album"]["id"]
    google.unlisted.add(new)
    assert svc.album_add(new, [key(1)])["added"] == 1
    # Once it was listed, its absence means something again, however new it is.
    listed = svc.album_create("Later shared")["album"]["id"]
    google.shared.add(listed)
    google.unlisted.discard(listed)
    svc.albums()
    google.unlisted.add(listed)
    writes = len(google.writes)
    for change in (lambda: svc.album_add(listed, [key(1)]), lambda: svc.album_remove(listed, [key(1)])):
        with pytest.raises(PhotosError):
            change()
    assert len(google.writes) == writes


def test_the_grace_of_a_new_album_is_judged_once_googles_list_has_been_read(svc, google, clock):
    new = svc.album_create("Picks")["album"]["id"]
    google.unlisted.add(new)
    clock.now += 119
    assert svc.album_add(new, [key(1)])["added"] == 1
    lookup = google.rpc

    def slow_lookup(payloads_):
        if payloads_[0].rpcid == "Z5xsfc":
            clock.now += 10  # the grace runs out meanwhile
        return lookup(payloads_)

    google.rpc = slow_lookup
    with pytest.raises(PhotosError) as caught:
        svc.album_add(new, [key(2)])
    assert caught.value.code == "invalid_argument" and google.albums[new] == [key(1)]


def test_remove_takes_out_only_what_the_album_holds(svc, google):
    done = svc.album_remove(ALBUM, [key(8), key(5), key(2)])
    assert google.writes == [
        [("ycV3Nd", [[key(5), key(2)]])]
    ]  # key(5) is on the album's second page; key(8) is not in it
    assert done["removed"] == 2 and done["album"]["count"] == 3 and done["not_in_album"] == [key(8)]
    assert [(a["action"], a["items"]) for a in audit(svc)] == [("remove", 2)]


def test_removing_from_a_shared_album_names_the_album(svc, google):
    svc.album_remove(SHARED, [key(9)])
    assert google.writes[-1][0][0] == "LjmOue" and google.writes[-1][0][1][:2] == [[SHARED], [[key(9)]]]


def test_ids_not_in_the_album_are_never_removed(svc, google):
    with pytest.raises(PhotosError) as caught:
        svc.album_remove(ALBUM, [key(8)])
    assert caught.value.code == "invalid_argument" and google.writes == []


def test_the_write_budget_stops_changes_before_they_are_sent(svc, google):
    svc.state.set_budgets(rpc_budget=3000, thumb_budget=2000)
    svc.state.write_budget = 1
    with pytest.raises(PhotosError) as caught:
        svc.album_add(ALBUM, [key(7), key(8)])
    assert caught.value.code == "budget_exhausted" and google.writes == []


def test_an_unknown_outcome_is_logged_and_never_repeated(svc, google):
    google.fail_write = PhotosError("outcome_unknown")
    with pytest.raises(PhotosError) as caught:
        svc.album_create("Picks")
    assert caught.value.code == "outcome_unknown"
    assert audit(svc)[-1] == {"at": audit(svc)[-1]["at"], "action": "create", "album": None, "items": 0,
                              "outcome": "outcome_unknown"}  # fmt: skip


# -- the transport ----------------------------------------------------------------------------------------------------


def test_the_transport_keeps_reads_and_changes_apart(tmp_path, clock):
    transport, _ = make_transport(tmp_path, {PAGE: [status(200)]}, clock)
    with pytest.raises(RuntimeError):
        transport.write([payloads.GetSearchPage("x")])
    with pytest.raises(RuntimeError):
        transport.rpc([album_payloads.CreateAlbum("x")])


def test_a_change_is_never_retried_after_a_server_error(tmp_path, clock):
    from conftest import ok

    transport, sender = make_transport(
        tmp_path, {PAGE: ok(app_page(), "text/html"), BATCH: [status(500), status(500), status(500)]}, clock
    )
    with pytest.raises(PhotosError) as caught:
        transport.write([album_payloads.CreateAlbum("Picks")])
    assert caught.value.code == "outcome_unknown"
    assert sender.hosts().count("POST photos.google.com/_/PhotosUi/data/batchexecute") == 1
