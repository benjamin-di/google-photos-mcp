"""Items' own files and video stills: what is asked of Google, what a link hands on, and how the decoder is confined."""

from __future__ import annotations

import contextlib
import io
import os
import re
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from conftest import load, make_image, make_transport, ok, redirect, status
from PIL import Image
from starlette.testclient import TestClient

from photos_mcp import downloads, frames, lockdown
from photos_mcp.client import MediaSource
from photos_mcp.downloads import DownloadLinks, Spool
from photos_mcp.errors import PhotosError
from photos_mcp.transport import HttpResponse, Stopped

VIDEO_BASE = "https://photos.fife.usercontent.google.com/pw/VIDEO"
PHOTO_FILE = "https://photos.fife.usercontent.google.com/pw/PHOTOFILE"
SIGNED = "https://video-downloads.googleusercontent.com/SIGNED"
HEIC = b"\0\0\0\x18ftypheic" + b"h" * 200_000


def item(kind: str, filename: str, size: int) -> tuple[str, list, list]:
    info, ext = load("VrseUb"), load("fDcn4b")
    key = info[0][0]
    info += [None] * (13 - len(info))
    if kind == "photo":
        info[0][-1].pop("76647426")
        info[1] = PHOTO_FILE
    else:
        info[0][-1]["76647426"] = [10_000]
        info[1] = None
    info[12] = VIDEO_BASE + "=w10-h10"
    ext[0][0], ext[0][2], ext[0][5] = key, filename, size
    return key, info, ext


@pytest.fixture
def links(service, clock, tmp_path):
    return DownloadLinks("https://example.com/photos", lambda _: service, clock=clock, directory=tmp_path / "spool")


def use(transport, kind, filename, size):
    key, transport.responses["VrseUb"], transport.responses["fDcn4b"] = item(kind, filename, size)
    return key


def path_of(entry) -> str:
    return urlsplit(entry["url"]).path.removeprefix("/photos/downloads")


# -- links ------------------------------------------------------------------------------------------------------------


def test_an_original_photo_is_the_uploaded_file_and_a_complete_download_uses_the_link_up(links, service, transport):
    key = use(transport, "photo", 'Caf\u00e9 "1".HEIC', len(HEIC))
    transport.media[PHOTO_FILE] = ("image/heif", HEIC)
    result = links.create(service, [key], 2048, "original")
    entry = result["items"][0]
    assert entry["original"] is True and entry["size_bytes"] == len(HEIC) and entry["mime_type"] == "image/heif"
    assert transport.media_gets == [PHOTO_FILE] and "place they were taken" in result["next_step"]
    assert "usercontent" not in str(result)
    with TestClient(links.app()) as client:
        assert client.head(path_of(entry)).headers["content-length"] == str(len(HEIC))
        got = client.get(path_of(entry))
        assert got.status_code == 200 and got.content == HEIC
        assert got.headers["content-type"] == "image/heif" and got.headers["content-length"] == str(len(HEIC))
        assert got.headers["content-disposition"].startswith('attachment; filename="Caf_ _1_.HEIC"; filename*=UTF-8')
        assert (
            "sandbox" in got.headers["content-security-policy"] and got.headers["x-content-type-options"] == "nosniff"
        )
        assert client.get(path_of(entry)).status_code == 404


@pytest.mark.parametrize(("recorded", "same", "name"), [(5000, True, "clip.MOV"), (4000, False, "clip.mp4")])
def test_a_video_says_whether_it_is_the_uploaded_file(links, service, transport, recorded, same, name):
    key = use(transport, "video", "clip.MOV", recorded)
    transport.media[VIDEO_BASE + "=dv"] = ("video/quicktime" if same else "video/mp4", b"v" * 5000)
    entry = links.create(service, [key], 2048, "original")["items"][0]
    assert (entry["original"], entry["filename"], entry["size_bytes"]) == (same, name, 5000)
    with TestClient(links.app()) as client:
        assert client.get(path_of(entry)).content == b"v" * 5000


def test_a_broken_original_may_be_tried_a_few_times(links, service, transport, monkeypatch):
    monkeypatch.setattr(downloads, "ORIGINAL_TRIES", 3)
    key = use(transport, "photo", "a.jpg", 9)
    good = transport.media[PHOTO_FILE] = ("image/jpeg", b"123456789")
    first, second = (links.create(service, [key], 2048, "original")["items"][0] for _ in range(2))
    with TestClient(links.app()) as client:
        transport.media[PHOTO_FILE] = PhotosError("upstream_error")
        assert [client.get(path_of(first)).status_code for _ in range(2)] == [503, 503]
        transport.media[PHOTO_FILE] = good
        assert client.get(path_of(first)).content == b"123456789"  # the third try
        transport.media[PHOTO_FILE] = PhotosError("item_unavailable")
        assert [client.get(path_of(second)).status_code for _ in range(3)] == [404] * 3
        assert not links.links and not links.running  # gone with its third try, not with a fourth
        assert client.head(path_of(second)).status_code == 404


def test_a_file_that_is_not_the_promised_one_is_not_sent(links, service, transport):
    key = use(transport, "video", "a.mp4", 9)
    transport.media[VIDEO_BASE + "=dv"] = ("video/mp4", b"small")
    entry = links.create(service, [key], 2048, "original")["items"][0]
    transport.media[VIDEO_BASE + "=dv"] = ("video/mp4", b"processed")
    with TestClient(links.app()) as client:
        assert client.get(path_of(entry)).status_code == 404


def test_one_items_failure_leaves_the_others_their_links(links, service, transport):
    keys = [f"AF1QipMANY{n}" + "0" * 20 for n in range(3)]

    def info(payload):
        data = item("photo", "a.jpg", 9)[1]
        data[0][0] = payload.data[0]
        return [] if payload.data[0] == keys[1] else data

    use(transport, "photo", "a.jpg", 9)
    transport.responses["VrseUb"] = info
    transport.media[PHOTO_FILE] = ("image/jpeg", b"123456789")
    transport.image = make_image(300, 200)
    for form in ("original", "jpeg"):
        before = len(transport.calls)
        entries = links.create(service, keys, 256, form)["items"]
        assert ["url" in e for e in entries] == [True, False, True], form
        assert entries[1]["error"]["code"] == "item_unavailable"
        assert len(transport.calls) == before + 1  # every item looked up in one request
    transport.responses["VrseUb"] = PhotosError("upstream_error")
    entries = links.create(service, keys, 256)["items"]
    assert [e["error"]["code"] for e in entries] == ["upstream_error"] * 3


SOURCE = MediaSource("k" * 12, PHOTO_FILE, False, "a.mp4", 9)


def head_of(size: int) -> HttpResponse:
    return HttpResponse(200, {"content-type": "video/mp4", "content-length": str(size)}, b"")


@contextlib.contextmanager
def served(tmp_path, fetch, *, size=9, valid=lambda: True, guard=contextlib.nullcontext):
    """One OriginalResponse behind real uvicorn and the deployment's shield; yields (connect, finished)."""
    import asyncio

    import uvicorn

    finished: list[bool] = []

    async def app(scope, receive, send):
        if scope["type"] != "http":
            return
        copy = downloads.Copy(None, None, b"", "a.mp4", 0, original=SOURCE, size=size)
        response = downloads.OriginalResponse(
            copy=copy, directory=tmp_path, fetch=fetch, guard=guard, valid=valid, finished=finished.append
        )
        await asyncio.shield(asyncio.create_task(response(scope, receive, send)))  # as deployment.Admission

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_config=None, lifespan="off"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    wait_for(lambda: server.started)
    port = server.servers[0].sockets[0].getsockname()[1]

    def connect() -> socket.socket:
        sock = socket.create_connection(("127.0.0.1", port), timeout=10)
        sock.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
        return sock

    try:
        yield connect, finished
    finally:
        server.should_exit = True
        thread.join(10)


def wait_for(check, seconds=10.0):
    end = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.01)


def received(sock: socket.socket, until: bytes | None = None) -> bytes:
    data = b""
    while until is None or until not in data:
        piece = sock.recv(65536)
        if not piece:
            break
        data += piece
    return data


def test_a_cut_transfer_never_looks_complete(tmp_path):
    def fetch(spool):
        spool.on_head(head_of(9))
        spool.write(b"par")
        raise PhotosError("upstream_error")

    with served(tmp_path, fetch) as (connect, finished), connect() as sock:
        answer = received(sock)  # to the end: the server closes the connection
        wait_for(lambda: finished)
    assert b"content-length: 9" in answer.lower() and answer.endswith(b"\r\n\r\npar") and finished == [False]


def test_a_client_that_left_early_did_not_complete_the_download(tmp_path):
    part = threading.Event()

    def fetch(spool):
        spool.on_head(head_of(9))
        spool.write(b"par")
        part.wait(10)
        time.sleep(0.1)
        spool.write(b"tially")

    with served(tmp_path, fetch) as (connect, finished):
        with connect() as sock:
            received(sock, b"par")
        part.set()
        wait_for(lambda: finished)
    assert finished == [False]


def test_the_whole_file_completes_it_though_the_fetch_winds_up_later(tmp_path):
    release = threading.Event()

    def fetch(spool):
        spool.on_head(head_of(9))
        spool.write(b"123456789")
        release.wait(10)

    with served(tmp_path, fetch) as (connect, finished):
        with connect() as sock:
            assert received(sock, b"123456789").endswith(b"123456789")
        time.sleep(0.2)
        release.set()
        wait_for(lambda: finished)
    assert finished == [True]


def test_disconnecting_the_account_before_the_head_answers_404(tmp_path, monkeypatch):
    monkeypatch.setattr(downloads, "RECHECK", 0.05)
    allowed = [True]

    def fetch(spool):
        allowed[0] = False
        time.sleep(0.3)
        spool.on_head(head_of(9))
        spool.write(b"123456789")

    with served(tmp_path, fetch, valid=lambda: allowed[0]) as (connect, finished), connect() as sock:
        assert received(sock, b"\r\n\r\n").startswith(b"HTTP/1.1 404")
        wait_for(lambda: finished)
    assert finished == [False]


def test_disconnecting_the_account_ends_a_download_nobody_reads(tmp_path, monkeypatch):
    """The sending is stuck on a client that reads nothing; the look at the account runs beside it."""
    monkeypatch.setattr(downloads, "RECHECK", 0.05)
    allowed, stopped, held = [True], threading.Event(), []

    @contextlib.contextmanager
    def guard():
        held.append(True)
        yield
        held.clear()

    size = 64 * 1024**2

    def fetch(spool):
        spool.on_head(head_of(size))
        try:
            for _ in range(size // 65536 - 1):
                spool.write(b"x" * 65536)
            while True:
                time.sleep(0.02)
                spool.write(b"")
                if spool._stopped:
                    raise Stopped
        except Stopped:
            stopped.set()

    with (
        served(tmp_path, fetch, size=size, valid=lambda: allowed[0], guard=guard) as (connect, finished),
        connect() as sock,
    ):
        received(sock, b"\r\n\r\n")  # and then nothing more is read
        time.sleep(0.3)
        assert held and not finished
        allowed[0] = False
        wait_for(lambda: finished and not held, 5)
    assert stopped.is_set() and finished == [False]


def test_many_downloads_at_once_neither_fill_the_disk_nor_starve_the_tools(links, service, transport, monkeypatch):
    """Only so many originals run at once; the others hear 503 without losing a try, and the threads the tools run
    in stay free."""
    import asyncio

    import anyio.to_thread

    monkeypatch.setattr(downloads, "_threads", None)
    key = use(transport, "photo", "a.jpg", 9)
    transport.media[PHOTO_FILE] = ("image/jpeg", b"123456789")
    made = [links.create(service, [key], 256, "original")["items"][0] for _ in range(downloads.ACCOUNT_LINKS)]
    assert links.create(service, [key], 256, "original")["items"][0]["error"]["code"] == "busy"
    release, started = threading.Event(), []

    def slow(source, on_head, sink, stopped):
        started.append(source)
        release.wait(10)
        on_head(head_of(9))
        sink(b"123456789")

    monkeypatch.setattr(service, "stream_media", slow)

    async def scenario():
        answers: list[int] = []

        async def get(entry):
            async def receive():
                await asyncio.Event().wait()

            async def send(message):
                if message["type"] == "http.response.start":
                    answers.append(message["status"])

            scope = {"type": "http", "method": "GET", "path": path_of(entry), "query_string": b"", "headers": []}
            await links.app()(scope, receive, send)

        jobs = [asyncio.create_task(get(entry)) for entry in made]
        while len(started) < downloads.ACCOUNT_RUNNING:
            await asyncio.sleep(0.01)
        assert await asyncio.wait_for(anyio.to_thread.run_sync(lambda: "free"), 2) == "free"
        await asyncio.wait(jobs, timeout=1)
        assert answers == [503] * (len(made) - downloads.ACCOUNT_RUNNING)
        release.set()
        await asyncio.wait_for(asyncio.gather(*jobs), 10)
        assert answers.count(200) == downloads.ACCOUNT_RUNNING == len(started)

    asyncio.run(scenario())
    assert sorted(links.tries.values()) == [1] * downloads.ACCOUNT_RUNNING or not links.running
    assert sum(not c.handed for c in links.links.values()) == len(made) - downloads.ACCOUNT_RUNNING


def test_a_revoked_account_gets_no_further_request_not_even_the_next_redirect(tmp_path, clock, monkeypatch):
    """The transport asks before each request, so nothing depends on how often the watcher looks."""
    from photos_mcp.cache import ThumbCache
    from photos_mcp.client import PhotosService

    monkeypatch.setattr(downloads, "RECHECK", 60.0)
    revision = [("epoch", 0)]

    def away(*_):
        revision[0] = ("epoch", 1)  # disconnected while Google answers
        return redirect(SIGNED)

    transport, sender = make_transport(tmp_path, {FIFE: away, DOWNLOADS: ok(b"123456789", "video/mp4")}, clock)
    service = PhotosService(transport, ThumbCache(tmp_path / "cache", 0))
    links = DownloadLinks("https://example.com/photos", lambda _: service, clock=clock, directory=tmp_path / "spool",
                          revision_for=lambda account: revision[0])  # fmt: skip
    url, _ = links._link(service, jpeg=b"", filename="a.mp4", size=9, original=SOURCE)
    with TestClient(links.app()) as client:
        assert client.get(path_of({"url": url})).status_code == 404
    assert len(sender.requests) == 1


def test_a_client_that_takes_nothing_is_given_up(tmp_path, monkeypatch):
    monkeypatch.setattr(downloads, "STALL", 0.3)
    size = 64 * 1024**2

    def fetch(spool):
        spool.on_head(head_of(size))
        for _ in range(size // 65536):
            spool.write(b"x" * 65536)

    with served(tmp_path, fetch, size=size) as (connect, finished), connect() as sock:
        received(sock, b"\r\n\r\n")
        wait_for(lambda: finished, 5)
    assert finished == [False]


def test_a_slow_client_that_keeps_reading_is_not_given_up():
    """Buffers on the way (the kernel's here, a proxy's and a tunnel's elsewhere) take megabytes at a time, so to a
    client at 0.3 Mbit/s nothing may go out for minutes though it reads all the time."""
    slowest, buffered = 0.3e6 / 8, 8 * 1024**2
    assert buffered / slowest <= downloads.STALL


def original_link(links, service, transport, data=HEIC):
    key = use(transport, "photo", "a.heic", len(data))
    transport.media[PHOTO_FILE] = ("image/heif", data)
    return links.create(service, [key], 2048, "original")["items"][0]


def test_an_interrupted_original_resumes_where_it_broke_off(links, service, transport, monkeypatch, caplog):
    caplog.set_level("INFO")
    entry = original_link(links, service, transport)
    real = service.stream_media

    def breaks(source, on_head, sink, stopped):
        on_head(HttpResponse(200, {"content-type": "image/heif", "content-length": str(len(HEIC))}, b""))
        sink(HEIC[:70_000])
        raise PhotosError("upstream_error")

    monkeypatch.setattr(service, "stream_media", breaks)
    with TestClient(links.app()) as client:
        head = client.head(path_of(entry)).headers
        assert head["accept-ranges"] == "bytes" and re.fullmatch(r'"[0-9a-f]{32}"', head["etag"])
        assert client.get(path_of(entry)).content == HEIC[:70_000]
        ours = " ".join(r.getMessage() for r in caplog.records if r.name.startswith("photos_mcp"))
        assert "ended early: Google's side broke (from byte 0, sent 70000 of 200012 bytes" in ours
        assert path_of(entry)[1:] not in ours
        monkeypatch.setattr(service, "stream_media", real)
        for wrong in ('"other"', "Wed, 21 Oct 2026 07:28:00 GMT"):  # another file: from the start, and it is complete
            link = original_link(links, service, transport)
            got = client.get(path_of(link), headers={"range": "bytes=70000-", "if-range": wrong})
            assert got.status_code == 200 and got.content == HEIC
        got = client.get(path_of(entry), headers={"range": "bytes=70000-", "if-range": head["etag"]})
        assert got.status_code == 206 and got.content == HEIC[70_000:] and got.headers["etag"] == head["etag"]
        assert got.headers["content-range"] == f"bytes 70000-{len(HEIC) - 1}/{len(HEIC)}"
        assert got.headers["content-length"] == str(len(HEIC) - 70_000)
        assert client.get(path_of(entry)).status_code == 404  # now it is complete


def test_what_was_lost_after_the_server_handed_all_over_can_still_be_fetched(links, service, transport, clock):
    """The last megabytes wait in buffers on the way when the server is done: a client cut off then lacks them, and
    the server cannot know. Only a rest is served: no new download, and not for longer than before."""
    entry = original_link(links, service, transport)
    with TestClient(links.app()) as client:
        assert client.get(path_of(entry)).content == HEIC
        assert client.get(path_of(entry)).status_code == client.head(path_of(entry)).status_code == 404
        assert client.get(path_of(entry), headers={"range": "bytes=0-"}).status_code == 404
        rest = client.get(path_of(entry), headers={"range": "bytes=150000-"})
        assert rest.status_code == 206 and rest.content == HEIC[150_000:]
        assert client.get(path_of(entry), headers={"range": "bytes=9-", "if-range": '"other"'}).status_code == 404
        clock.now += downloads.TTL + 1
        assert client.get(path_of(entry), headers={"range": "bytes=150000-"}).status_code == 404


def test_links_already_used_leave_room_for_new_ones(links, service, transport, monkeypatch):
    monkeypatch.setattr(downloads, "ACCOUNT_LINKS", 1)
    monkeypatch.setattr(downloads, "MAX_LINKS", 1)
    with TestClient(links.app()) as client:
        for _ in range(3):
            assert client.get(path_of(original_link(links, service, transport))).content == HEIC


@pytest.mark.parametrize(
    "asked", ["bytes=0-", "bytes=0-1", "bytes=5-9", "bytes=-5", "bytes=1-,3-", "items=5-", "x", "bytes=300000-250000"]
)
def test_only_resuming_is_answered_in_part(links, service, transport, asked):
    entry = original_link(links, service, transport)
    with TestClient(links.app()) as client:
        got = client.get(path_of(entry), headers={"range": asked})
        assert got.status_code == 200 and got.content == HEIC


def test_two_range_or_if_range_headers_are_not_answered_in_part(links, service, transport):
    with TestClient(links.app()) as client:
        for twice in ([("range", "bytes=50-"), ("range", "bytes=10-20")], None):
            entry = original_link(links, service, transport)
            etag = client.head(path_of(entry)).headers["etag"]
            sent = twice or [("range", "bytes=50-"), ("if-range", etag), ("if-range", '"other"')]
            got = client.get(path_of(entry), headers=sent)
            assert got.status_code == 200 and got.content == HEIC


def test_an_empty_original_is_an_answer_too_and_uses_the_link_up(links, service, transport):
    entry = original_link(links, service, transport, b"")
    with TestClient(links.app()) as client:
        got = client.get(path_of(entry))
        assert got.status_code == 200 and got.content == b""
        assert client.get(path_of(entry)).status_code == 404


def test_a_large_file_over_a_slow_route_has_tries_enough():
    """At 0.4 Mbit/s one try of DELIVERY_DEADLINE carries about 90 MB."""
    assert downloads.ORIGINAL_TRIES * downloads.DELIVERY_DEADLINE * 0.4e6 / 8 >= 800e6


def test_a_resume_past_the_end_costs_nothing(links, service, transport):
    entry = original_link(links, service, transport)
    asked = len(transport.media_gets)
    with TestClient(links.app()) as client:
        for start in (len(HEIC), len(HEIC) + 1):
            got = client.get(path_of(entry), headers={"range": f"bytes={start}-"})
            assert got.status_code == 416 and got.headers["content-range"] == f"bytes */{len(HEIC)}"
        assert len(transport.media_gets) == asked and not links.tries
        assert client.get(path_of(entry)).content == HEIC


def test_googles_rendition_of_a_video_is_never_pieced_together(links, service, transport):
    """Google may make it anew between two requests: the same length would not mean the same bytes."""
    key = use(transport, "video", "clip.MOV", 4000)
    transport.media[VIDEO_BASE + "=dv"] = ("video/mp4", b"v" * 5000)
    entry = links.create(service, [key], 2048, "original")["items"][0]
    with TestClient(links.app()) as client:
        head = client.head(path_of(entry)).headers
        assert "etag" not in head and "accept-ranges" not in head
        got = client.get(path_of(entry), headers={"range": "bytes=100-"})
        assert got.status_code == 200 and len(got.content) == 5000


def test_a_download_that_began_can_be_resumed_after_the_link_would_have_expired(
    links, service, transport, clock, monkeypatch
):
    entry, untouched = (original_link(links, service, transport) for _ in range(2))
    real = service.stream_media

    def slow_then_broken(source, on_head, sink, stopped):
        on_head(HttpResponse(200, {"content-type": "image/heif", "content-length": str(len(HEIC))}, b""))
        sink(HEIC[:10])
        clock.now += downloads.TTL + 60
        raise PhotosError("upstream_error")

    monkeypatch.setattr(service, "stream_media", slow_then_broken)
    with TestClient(links.app()) as client:
        assert client.get(path_of(entry)).content == HEIC[:10]
        monkeypatch.setattr(service, "stream_media", real)
        assert client.get(path_of(untouched)).status_code == 404
        clock.now += downloads.TTL - 60
        got = client.get(path_of(entry), headers={"range": "bytes=10-"})
        assert got.status_code == 206 and got.content == HEIC[10:]


def test_a_download_that_never_sent_a_byte_keeps_its_expiry(links, service, transport, clock, monkeypatch):
    entry = original_link(links, service, transport)

    def fails(source, on_head, sink, stopped):
        clock.now += downloads.TTL - 1
        raise PhotosError("upstream_error")

    monkeypatch.setattr(service, "stream_media", fails)
    with TestClient(links.app()) as client:
        assert client.get(path_of(entry)).status_code == 503
        clock.now += 2
        assert client.get(path_of(entry)).status_code == 404


def test_a_client_that_reconnects_before_its_old_connection_ended_is_told_to_wait(links, service, transport, clock):
    """Also past the first expiry: a 404 would end a download that only has to try again."""
    entry = original_link(links, service, transport)
    token = path_of(entry)[1:]
    links.running.add(token)
    clock.now += downloads.TTL + 1
    with TestClient(links.app()) as client:
        got = client.get(path_of(entry), headers={"range": "bytes=10-"})
        assert got.status_code == 503 and got.headers["retry-after"]
        links.running.clear()
        assert client.get(path_of(entry)).status_code == 404


def test_a_spool_is_read_while_it_grows_and_holds_no_file_name(tmp_path):
    spool = Spool(tmp_path)
    spool.on_head(HttpResponse(200, {}, b""))
    spool.write(b"abc")
    assert spool.read(0) == b"abc" and list(tmp_path.iterdir()) == []
    threading.Timer(0.05, lambda: (spool.write(b"def"), spool.finish())).start()
    got, offset = b"", 3
    while offset < 6:
        piece = spool.read(offset)
        got, offset = got + piece, offset + len(piece)
    assert got == b"def" and spool.read(6) == b""
    spool.stop()
    with pytest.raises(Stopped):
        spool.write(b"x")
    spool.close()


def test_names_and_types_from_google_are_made_harmless():
    assert downloads.safe_name("../../etc/pass\r\nwd.jpg", "x") == "_.._etc_pass__wd.jpg"
    assert downloads.safe_name("\u202egpj.exe", "x") == "_gpj.exe" and downloads.safe_name(None, "photo-1") == "photo-1"
    for bad in ("text/html", "image/svg+xml", "video/mp4; x=\r\n", None):
        assert downloads.safe_mime(bad) == "application/octet-stream"


# -- the transport ----------------------------------------------------------------------------------------------------


def fetch(transport, url=VIDEO_BASE + "=dv", max_bytes=10**6):
    heads, body = [], []
    transport.fetch_media(url, max_bytes=max_bytes, on_head=heads.append, sink=body.append)
    return heads, b"".join(body)


FIFE = ("GET", "photos.fife.usercontent.google.com")
DOWNLOADS = ("GET", "video-downloads.googleusercontent.com")


def test_a_video_is_one_redirect_away_and_the_signed_host_gets_no_cookie(tmp_path, clock):
    transport, sender = make_transport(
        tmp_path, {FIFE: redirect(SIGNED), DOWNLOADS: ok(b"0123456789", "video/mp4")}, clock
    )
    heads, body = fetch(transport)
    assert body == b"0123456789" and heads[0].content_type == "video/mp4"
    assert "cookie" in sender.requests[0]["headers"] and "cookie" not in sender.requests[1]["headers"]
    assert transport.state.describe()["budgets"]["thumb_left"] == 1999


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        (redirect("https://evil.example/x"), "item_unavailable"),
        (redirect("http://video-downloads.googleusercontent.com/x"), "item_unavailable"),
        (redirect("https://accounts.google.com/ServiceLogin"), "media_session_required"),
        (redirect("https://www.google.com/sorry/index"), "blocked"),
        (status(429), "blocked"),
        (status(404), "item_unavailable"),
        (status(500), "upstream_error"),
        (ok(b"<html>", "text/html"), "media_session_required"),
        (ok(b"x" * 11, "video/mp4"), "item_unavailable"),
    ],
)
def test_a_media_failure_is_the_items_own(tmp_path, clock, answer, code):
    transport, _ = make_transport(tmp_path, {FIFE: answer}, clock)
    with pytest.raises(PhotosError) as caught:
        fetch(transport, max_bytes=10)
    assert caught.value.code == code
    assert transport.state.dead_code(transport.current_snapshot().generation) is None


def test_media_starts_on_the_image_host_only(tmp_path, clock):
    transport, sender = make_transport(tmp_path, {}, clock)
    for url in (SIGNED, "https://photos.google.com/x", "https://evil.example/x", "http://lh3.googleusercontent.com/x"):
        with pytest.raises(PhotosError):
            fetch(transport, url)
    assert sender.requests == []


def test_a_transfer_is_retried_only_before_its_first_byte(tmp_path, clock):
    cut = ok(b"0123456789", "video/mp4")
    cut.headers["x-test-cut"] = "1"
    transport, sender = make_transport(tmp_path, {FIFE: [cut, ok(b"0123456789", "video/mp4")]}, clock)
    with pytest.raises(PhotosError) as caught:
        fetch(transport)
    assert caught.value.code == "upstream_error" and len(sender.requests) == 1
    transport, sender = make_transport(tmp_path, {FIFE: [status(503), ok(b"0123456789", "video/mp4")]}, clock)
    assert fetch(transport)[1] == b"0123456789" and len(sender.requests) == 2


def test_the_real_sender_streams_drops_other_bodies_and_notices_a_short_one():
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from conftest import SESSION_FIXTURE

    from photos_mcp.session import read_snapshot
    from photos_mcp.transport import BodyTooLarge, CurlSender, NetworkError

    SIZE = 30_000_000
    sent: list[int] = []

    asked: list[str | None] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(self.headers.get("accept-encoding"))
            self.send_response(302 if self.path == "/away" else 200)
            if self.path != "/nolength":
                self.send_header("Content-Length", str(SIZE))
            if self.path == "/encoded":
                self.send_header("Content-Encoding", "gzip")
            self.end_headers()
            with contextlib.suppress(OSError):
                for _ in range(SIZE // 10_000 if self.path != "/short" else 3):
                    self.wfile.write(b"z" * 10_000)
                    sent.append(10_000)

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        sender = CurlSender(read_snapshot(SESSION_FIXTURE))
        base = f"http://127.0.0.1:{httpd.server_port}"

        def stream(path, max_bytes=10**8, on_head=lambda head: None):
            body: list[bytes] = []
            plain = [("accept-encoding", "identity;q=1, *;q=0")]
            head = sender.stream("GET", base + path, headers=plain, max_bytes=max_bytes,
                                 on_head=on_head, sink=body.append)  # fmt: skip
            return head.status, sum(map(len, body))

        assert stream("/") == (200, SIZE) and stream("/away") == (302, 0)
        assert set(asked) == {"identity;q=1, *;q=0"}
        with pytest.raises(BodyTooLarge):
            stream("/", max_bytes=1000)
        for path in ("/short", "/nolength", "/encoded"):
            with pytest.raises(NetworkError):
                stream(path)

        # A sink that stalls stalls the sender: what waits is in the sockets' buffers, not in this process.
        sent.clear()
        stalled: list[int] = []

        def slow(chunk):
            if not stalled:
                time.sleep(1.0)
                stalled.append(sum(sent))

        sender.stream("GET", base + "/", headers=[], max_bytes=10**8, on_head=lambda head: None, sink=slow)
        assert stalled[0] < SIZE / 2, stalled

        def stop(head):
            raise Stopped

        got: list[bytes] = []
        with pytest.raises(Stopped):
            sender.stream("GET", base + "/", headers=[], max_bytes=10**8, on_head=stop, sink=got.append)
        assert got == []

        def full(chunk):
            got.append(chunk)
            raise OSError("disk full")

        sent.clear()
        with pytest.raises(OSError, match="disk full"):
            sender.stream("GET", base + "/", headers=[], max_bytes=10**8, on_head=lambda head: None, sink=full)
        assert len(got) == 1 and sum(sent) < SIZE  # asked once, and the server was cut off
    finally:
        httpd.shutdown()


def test_a_transfer_may_take_long_while_it_moves_and_ends_when_it_stalls(monkeypatch):
    """The time limits are curl's own: on connecting, on standing still and on the whole, never their sum on all."""
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from conftest import SESSION_FIXTURE

    from photos_mcp import transport
    from photos_mcp.session import read_snapshot

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "40")
            self.end_headers()
            with contextlib.suppress(OSError):
                for _ in range(40 if self.path == "/slow" else 1):
                    self.wfile.write(b"z")
                    time.sleep(0.1)
                if self.path == "/stall":
                    time.sleep(8)

        def log_message(self, *args):
            pass

    # Shorter than the transfer, each and together: the old limit was CONNECT_TIMEOUT + READ_TIMEOUT on all of it.
    monkeypatch.setattr(transport, "CONNECT_TIMEOUT", 1.0)
    monkeypatch.setattr(transport, "READ_TIMEOUT", 1.0)
    monkeypatch.setattr(transport, "MEDIA_STALL", 2)
    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        sender = transport.CurlSender(read_snapshot(SESSION_FIXTURE))
        base = f"http://127.0.0.1:{httpd.server_port}"
        got: list[bytes] = []
        sender.stream("GET", base + "/slow", headers=[], max_bytes=100, on_head=lambda head: None, sink=got.append)
        assert b"".join(got) == b"z" * 40
        started = time.monotonic()
        with pytest.raises(transport.NetworkError):
            sender.stream("GET", base + "/stall", headers=[], max_bytes=100, on_head=lambda h: None, sink=got.append)
        assert time.monotonic() - started < 7
    finally:
        httpd.shutdown()
    from photos_mcp.connection_controls import ConnectionAdmission

    drain = ConnectionAdmission.drain.__kwdefaults__["timeout"]
    monkeypatch.undo()
    assert drain > transport.CONNECT_TIMEOUT + transport.MEDIA_STALL


def test_once_stopped_no_further_request_is_made(tmp_path, clock):
    stopped = []

    def failing(*_):
        stopped.append(True)  # the account is disconnected while this request waits
        return status(503)

    transport, sender = make_transport(tmp_path, {FIFE: failing}, clock)
    transport.fetch_media(VIDEO_BASE + "=dv", max_bytes=9, on_head=lambda head: None, sink=lambda chunk: None,
                          stopped=lambda: bool(stopped))  # fmt: skip
    assert len(sender.requests) == 1


def test_a_malformed_address_is_only_its_own_items_failure(links, service, transport):
    from photos_mcp.transport import host_allowed

    for bad in ("https://photos.google.com:nope/x", "https://[::1/x", "https://photos.google.com:99999/x"):
        assert host_allowed(bad) is False
    keys = [f"AF1QipMANY{n}" + "0" * 20 for n in range(3)]
    use(transport, "photo", "a.jpg", 9)

    def info(payload):
        data = item("photo", "a.jpg", 9)[1]
        data[0][0] = payload.data[0]
        if payload.data[0] == keys[1]:
            data[12] = "https://broken.example:nope/x"
        return data

    def image(url):
        if "nope" in url:
            raise ValueError("Port could not be cast")
        return make_image(300, 200)

    transport.responses["VrseUb"], transport.image = info, image
    entries = links.create(service, keys, 256)["items"]
    assert ["url" in e for e in entries] == [True, False, True]
    assert entries[1]["error"]["code"] == "internal_error"


# -- video stills -----------------------------------------------------------------------------------------------------

needs_decoder = pytest.mark.skipif(not frames.available(), reason="needs the video extra and a POSIX system")


@pytest.fixture(scope="module")
def clip() -> bytes:
    """10 s, 320x240: red fades out while blue fades in."""
    import av

    out = io.BytesIO()
    with av.open(out, "w", format="mp4") as container:
        stream = container.add_stream("mpeg4", rate=10)
        codec = stream.codec_context
        codec.width, codec.height, codec.pix_fmt = 320, 240, "yuv420p"
        for n in range(100):
            picture = Image.new("RGB", (320, 240), (250 - 2 * n, 0, 50 + 2 * n))
            container.mux(stream.encode(av.VideoFrame.from_image(picture)))
        container.mux(stream.encode())
    return out.getvalue()


@needs_decoder
def test_frames_are_spread_over_the_video_or_a_stretch_of_it(service, transport, clip):
    key = use(transport, "video", "clip.mp4", 1)
    transport.media[VIDEO_BASE + "=m18"] = ("video/mp4", clip)
    legend, sheet = service.video_frames(key, 4)
    assert [entry["at_s"] for entry in legend["legend"]] == [1.25, 3.75, 6.25, 8.75] and legend["duration_s"] == 10.0
    with Image.open(io.BytesIO(sheet)) as image:
        # Tiles of the video's own shape (320x240), so the sheet is all picture.
        assert image.size == (legend["width"], legend["height"]) == (2 * 320 + 3 * 6, 2 * 240 + 3 * 6)
        assert all(sum(image.getpixel((x, y))) > 200 for x in (12, 320, 340, 645) for y in (240, 330, 485))
        first, last = image.getpixel((160, 120)), image.getpixel((490, 370))
    assert first[0] > first[2] and last[2] > last[0]  # early: red; late: blue
    close, _ = service.video_frames(key, 2, 8.0, 99.0)
    assert [entry["at_s"] for entry in close["legend"]] == [8.5, 9.5]
    for bad in ((0,), (17,), (4, 5.0, 5.0), (4, 11.0), (4, -1.0)):
        with pytest.raises(PhotosError) as caught:
            service.video_frames(key, *bad)
        assert caught.value.code == "invalid_argument"


@needs_decoder
def test_a_photo_and_an_undecodable_video_are_typed_errors(service, transport):
    key = use(transport, "photo", "a.jpg", 1)
    with pytest.raises(PhotosError) as caught:
        service.video_frames(key)
    assert caught.value.code == "invalid_argument" and transport.media_gets == []
    use(transport, "video", "a.mp4", 1)
    transport.media[VIDEO_BASE + "=m18"] = ("video/mp4", b"\0\0\0\x18ftypmp42" + b"\0" * 5000)
    with pytest.raises(PhotosError) as caught:
        service.video_frames(key)
    assert caught.value.code == "item_unavailable"


@pytest.mark.skipif(not lockdown.supported(), reason="needs the system-call filter")
def test_a_locked_down_process_can_touch_nothing_but_what_it_holds(tmp_path):
    victim, output = tmp_path / "state.json", tmp_path / "out"
    victim.write_text("precious")
    output.touch()
    probe = f"""
import ctypes, os, signal, socket, sys, threading
from photos_mcp import lockdown
libc = ctypes.CDLL(None, use_errno=True)
held = os.open({str(output)!r}, os.O_RDONLY)
lockdown.enter()
def inspect():
    if libc.process_vm_readv(os.getppid(), None, 0, None, 0, 0) == -1:
        raise OSError(ctypes.get_errno(), "")
attempts = dict(
    open=lambda: open("/etc/hostname"), create=lambda: open({str(tmp_path / "new")!r}, "w"),
    unlink=lambda: os.unlink({str(victim)!r}), rename=lambda: os.rename({str(victim)!r}, {str(victim)!r} + "x"),
    truncate=lambda: os.truncate({str(victim)!r}, 0), chmod=lambda: os.chmod({str(victim)!r}, 0o777),
    socket=socket.socket, fork=os.fork, kill=lambda: os.kill({os.getpid()}, signal.SIGCONT),
    execute=lambda: os.execv("/bin/true", ["true"]), inspect=inspect, dup=lambda: os.dup(held),
    write_what_is_read=lambda: os.write(held, b"x"),
)
passed = []
for name, attempt in attempts.items():
    try:
        attempt()
        passed.append(name)
    except OSError:
        pass
os.write(1, (",".join(passed) or "nothing").encode())
"""
    done = subprocess.run([sys.executable, "-c", probe], capture_output=True, check=False, timeout=30)
    assert (done.returncode, done.stdout) == (0, b"nothing"), done.stderr[-500:]
    assert victim.read_text() == "precious"


def test_the_filter_names_the_kernels_own_numbers():
    header = Path("/usr/include/x86_64-linux-gnu/asm/unistd_64.h")
    if not header.exists():
        pytest.skip("no kernel headers here")
    numbers = dict(re.findall(r"#define __NR_(\w+) (\d+)", header.read_text()))
    assert {name: int(numbers[name]) for name in lockdown.ALLOWED} == {n: v[0] for n, v in lockdown.ALLOWED.items()}
    for machine in lockdown.MACHINES:
        assert len(lockdown.program(machine)) == 8 * (4 + len(lockdown.ALLOWED) + 2)


@needs_decoder
def test_h264_as_google_serves_it_decodes_under_the_filter(tmp_path):
    import av

    path = tmp_path / "h264.mp4"
    with av.open(str(path), "w") as container:
        stream = container.add_stream("libx264", rate=25)
        codec = stream.codec_context
        codec.width, codec.height, codec.pix_fmt = 640, 360, "yuv420p"
        for n in range(150):
            picture = Image.new("RGB", (640, 360), (0, 0, 250) if n < 75 else (0, 250, 0))
            container.mux(stream.encode(av.VideoFrame.from_image(picture)))
        container.mux(stream.encode())
    with path.open("rb") as video:
        stills = frames.sample(video, [1.0, 5.9], 512, tmp_path)
    colours = [Image.open(io.BytesIO(still)).getpixel((100, 100)) for still in stills if still]
    assert len(colours) == 2 and colours[0][2] > 200 and colours[1][1] > 200


@needs_decoder
def test_an_upright_phone_video_is_shown_upright_and_a_late_start_keeps_its_times(tmp_path):
    from fractions import Fraction

    import av

    source = io.BytesIO()
    colours = {0: (250, 0, 0), 50: (0, 250, 0), 170: (0, 0, 250), 900: (250, 250, 0)}
    with av.open(source, "w", format="mp4") as container:
        stream = container.add_stream("mpeg4", rate=100)
        codec = stream.codec_context
        codec.width, codec.height, codec.pix_fmt = 160, 96, "yuv420p"
        codec.time_base = Fraction(1, 1000)
        stream.time_base = Fraction(1, 1000)
        for at, colour in colours.items():
            frame = av.VideoFrame.from_image(Image.new("RGB", (160, 96), colour))
            frame.pts, frame.time_base = 2300 + at, Fraction(1, 1000)
            container.mux(stream.encode(frame))
        container.mux(stream.encode())
    with tempfile.TemporaryFile() as video:
        video.write(turned(source.getvalue()))
        stills = frames.sample(video, [0.05, 0.17, 0.16], 512, tmp_path)
    images = [Image.open(io.BytesIO(still)).convert("RGB") for still in stills if still]
    assert [image.size for image in images] == [(96, 160)] * 3
    strongest = [max(range(3), key=image.getpixel((48, 80)).__getitem__) for image in images]
    assert strongest == [1, 2, 1]  # exactly when it is due, the new frame; just before, still the old one


def turned(mp4: bytes) -> bytes:
    """The same file with a quarter turn in its track header, as phones write it."""
    at = mp4.index(b"tkhd") + 4 + 40  # version and flags, times, ids, layer and volume
    identity = struct.pack(">9i", 65536, 0, 0, 0, 65536, 0, 0, 0, 1 << 30)
    assert mp4[at : at + 36] == identity
    return mp4[:at] + struct.pack(">9i", 0, 65536, 0, -65536, 0, 0, 0, 0, 1 << 30) + mp4[at + 36 :]


def test_a_short_answer_from_the_decoder_is_refused():
    for data in (b"", b"\0\0\0\x05abc", b"\xff\xff\xff\xffabc", b"\0\0\0\x04II*\0"):  # the last: a TIFF
        with pytest.raises(PhotosError):
            frames._frames(data, 1)
    assert frames._frames(b"\0\0\0\x04\xff\xd8\xffx\0\0\0\0", 2) == [b"\xff\xd8\xffx", None]
