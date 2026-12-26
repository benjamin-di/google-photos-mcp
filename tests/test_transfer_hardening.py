"""Transfer hardening: ThumbCache accounting & atomicity, byte-verified 206 resume, upload deadlines & fairness."""

from __future__ import annotations

import asyncio
import hashlib
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import anyio
import pytest
from conftest import Clock, load, make_image
from starlette.testclient import TestClient
from test_accounts import make_settings

from photos_mcp import accounts, upload, uploads
from photos_mcp.cache import ThumbCache
from photos_mcp.downloads import DownloadLinks
from photos_mcp.errors import PhotosError
from photos_mcp.transport import HttpResponse
from photos_mcp.uploads import UploadLinks

PHOTO_FILE = "https://photos.fife.usercontent.google.com/pw/PHOTOFILE"
PNG = make_image(40, 30, "PNG")


def _disk_bytes(directory) -> int:
    return sum(p.stat().st_size for p in directory.rglob("*") if p.is_file())


# -- ThumbCache -------------------------------------------------------------------------------------------------------


def test_thumbcache_overwrite_preserves_exact_total_and_avoids_false_eviction(tmp_path):
    cache = ThumbCache(tmp_path / "cache", max_bytes=12_000)
    key = "AF1QipFAKEOVERWRITE01"
    other = "AF1QipFAKEOVERWRITE02"

    cache.put(other, 256, b"\xff\xd8\xff" + b"a" * 3_000, {"v": 0})
    for step in range(1, 8):
        payload = b"\xff\xd8\xff" + bytes([step]) * (2_000 + (step % 3) * 500)
        cache.put(key, 256, payload, {"v": step})
        assert cache.size() == _disk_bytes(tmp_path / "cache")

    # Overwriting one key repeatedly must not inflate _total and evict the other entry.
    assert cache.get(other, 256) is not None
    assert cache.get(key, 256)[1] == {"v": 7}


def test_thumbcache_concurrent_read_write_keeps_jpg_and_meta_paired(tmp_path):
    cache = ThumbCache(tmp_path / "cache", max_bytes=10 * 1024 * 1024)
    key = "AF1QipFAKECONCURRENT1"
    cache.put(key, 256, b"\xff\xd8\xff" + b"0" * 4096, {"tag": "0"})

    stop = threading.Event()
    mismatches: list[tuple[str, str]] = []
    errors: list[BaseException] = []

    def writer() -> None:
        try:
            for i in range(1, 250):
                tag = str(i % 10)
                cache.put(key, 256, b"\xff\xd8\xff" + tag.encode() * 4096, {"tag": tag})
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)
        finally:
            stop.set()

    def reader() -> None:
        try:
            while not stop.is_set():
                got = cache.get(key, 256)
                if got is None:
                    continue
                jpeg, meta = got
                body_tag = jpeg[3:4].decode("ascii")
                meta_tag = meta["tag"]
                if body_tag != meta_tag:
                    mismatches.append((body_tag, meta_tag))
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=writer)] + [threading.Thread(target=reader) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)

    assert not errors
    assert mismatches == []


def test_thumbcache_evict_scans_directory_once(tmp_path, monkeypatch):
    cache = ThumbCache(tmp_path / "cache", max_bytes=10_000)
    for i in range(3):
        cache.put(f"AF1QipFAKESCAN{i:04d}", 256, b"\xff\xd8\xff" + b"x" * 2_900, {"i": i})

    calls = 0
    real_files = cache._files

    def counting_files():
        nonlocal calls
        calls += 1
        return real_files()

    monkeypatch.setattr(cache, "_files", counting_files)
    cache.put("AF1QipFAKESCAN9999", 256, b"\xff\xd8\xff" + b"x" * 2_900, {"i": 99})
    assert calls == 1
    assert cache.size() == _disk_bytes(tmp_path / "cache")


# -- Byte-verified 206 download resume -------------------------------------------------------------------------------


def _make_original_entry(links, service, transport, data: bytes, filename: str = "a.heic"):
    info, ext = load("VrseUb"), load("fDcn4b")
    key = info[0][0]
    info += [None] * (13 - len(info))
    info[0][-1].pop("76647426")
    info[1] = PHOTO_FILE
    ext[0][0], ext[0][2], ext[0][5] = key, filename, len(data)
    transport.responses["VrseUb"], transport.responses["fDcn4b"] = info, ext
    transport.media[PHOTO_FILE] = ("image/heif", data)
    return links.create(service, [key], 2048, "original")["items"][0]


def _path_of(entry) -> str:
    return urlsplit(entry["url"]).path.removeprefix("/photos/downloads")


def test_resume_206_succeeds_without_upstream_etag_when_prefix_matches(
    service, transport, clock, tmp_path, monkeypatch
):
    data = b"\x00\x00\x00\x18ftypheic" + bytes(i % 251 for i in range(150_000))
    links = DownloadLinks("https://example.com/photos", lambda _: service, clock=clock, directory=tmp_path / "spool")
    entry = _make_original_entry(links, service, transport, data)
    path = _path_of(entry)
    calls = 0

    def stream(source, on_head, sink, stopped):
        nonlocal calls
        calls += 1
        on_head(HttpResponse(200, {"content-type": "image/heif", "content-length": str(len(data))}, b""))
        if calls == 1:
            sink(data[:50_000])
            raise PhotosError("upstream_error")
        sink(data)

    monkeypatch.setattr(service, "stream_media", stream)
    with TestClient(links.app()) as client:
        first = client.get(path)
        assert first.status_code == 200 and first.content == data[:50_000]
        etag = first.headers["etag"]
        resumed = client.get(path, headers={"range": "bytes=50000-", "if-range": etag})
        assert resumed.status_code == 206
        assert resumed.content == data[50_000:]
        assert first.content + resumed.content == data


def test_resume_206_aborts_when_upstream_prefix_bytes_change_without_etag(
    service, transport, clock, tmp_path, monkeypatch
):
    data_v1 = b"\x00\x00\x00\x18ftypheic" + b"A" * 150_000
    data_v2 = b"\x00\x00\x00\x18ftypheic" + b"B" * 150_000
    assert len(data_v1) == len(data_v2)
    links = DownloadLinks("https://example.com/photos", lambda _: service, clock=clock, directory=tmp_path / "spool")
    entry = _make_original_entry(links, service, transport, data_v1)
    path = _path_of(entry)
    calls = 0

    def stream(source, on_head, sink, stopped):
        nonlocal calls
        calls += 1
        on_head(HttpResponse(200, {"content-type": "image/heif", "content-length": str(len(data_v1))}, b""))
        if calls == 1:
            sink(data_v1[:50_000])
            raise PhotosError("upstream_error")
        sink(data_v2)

    monkeypatch.setattr(service, "stream_media", stream)
    with TestClient(links.app()) as client:
        first = client.get(path)
        assert first.status_code == 200 and first.content == data_v1[:50_000]
        resumed = client.get(path, headers={"range": "bytes=50000-", "if-range": first.headers["etag"]})
        assert resumed.status_code == 404
        assert resumed.content == b""


@pytest.mark.parametrize(
    ("first_headers", "second_headers"),
    [
        ({"etag": '"v1"'}, {"etag": '"v2"'}),
        ({"etag": '"v1"'}, {}),
        ({"last-modified": "Wed, 21 Oct 2026 07:28:00 GMT"}, {"last-modified": "Thu, 22 Oct 2026 07:28:00 GMT"}),
        ({"last-modified": "Wed, 21 Oct 2026 07:28:00 GMT"}, {}),
    ],
)
def test_resume_206_aborts_when_upstream_validators_change_or_drop(
    service, transport, clock, tmp_path, monkeypatch, first_headers, second_headers
):
    data = b"\x00\x00\x00\x18ftypheic" + b"X" * 80_000
    links = DownloadLinks("https://example.com/photos", lambda _: service, clock=clock, directory=tmp_path / "spool")
    entry = _make_original_entry(links, service, transport, data)
    path = _path_of(entry)
    calls = 0

    def stream(source, on_head, sink, stopped):
        nonlocal calls
        calls += 1
        base = {"content-type": "image/heif", "content-length": str(len(data))}
        if calls == 1:
            on_head(HttpResponse(200, {**base, **first_headers}, b""))
            sink(data[:30_000])
            raise PhotosError("upstream_error")
        on_head(HttpResponse(200, {**base, **second_headers}, b""))
        sink(data)

    monkeypatch.setattr(service, "stream_media", stream)
    with TestClient(links.app()) as client:
        first = client.get(path)
        assert first.status_code == 200 and first.content == data[:30_000]
        resumed = client.get(path, headers={"range": "bytes=30000-", "if-range": first.headers["etag"]})
        assert resumed.status_code == 404
        assert resumed.content == b""


def test_resume_206_records_checkpoints_across_large_files(service, transport, clock, tmp_path, monkeypatch):
    data = b"\x00\x00\x00\x18ftypheic" + bytes(i % 251 for i in range(1_300_000))
    links = DownloadLinks("https://example.com/photos", lambda _: service, clock=clock, directory=tmp_path / "spool")
    entry = _make_original_entry(links, service, transport, data)
    path = _path_of(entry)
    token = path.lstrip("/")
    calls = 0

    def stream(source, on_head, sink, stopped):
        nonlocal calls
        calls += 1
        on_head(HttpResponse(200, {"content-type": "image/heif", "content-length": str(len(data))}, b""))
        if calls == 1:
            sink(data[:1_100_000])
            raise PhotosError("upstream_error")
        sink(data)

    monkeypatch.setattr(service, "stream_media", stream)
    with TestClient(links.app()) as client:
        first = client.get(path)
        assert first.status_code == 200 and len(first.content) == 1_100_000
        saved = links.links[token]
        assert saved.prefix_checkpoints[-1] == (1_100_000, hashlib.sha256(data[:1_100_000]).hexdigest())
        resumed = client.get(path, headers={"range": "bytes=1100000-", "if-range": first.headers["etag"]})
        assert resumed.status_code == 206 and resumed.content == data[1_100_000:]


# -- Upload total deadline & per-account fairness --------------------------------------------------------------------


def test_trickle_upload_hits_overall_deadline_and_releases_slot(tmp_path, monkeypatch):
    settings = make_settings(tmp_path, PHOTOS_PUBLIC_URL="https://example.com/photos")
    monkeypatch.setattr(uploads, "BODY_IDLE", 1.0)
    monkeypatch.setattr(uploads, "BODY_DEADLINE", 0.25)

    class Svc:
        account = SimpleNamespace(id="acct-a", email="a@example.com", created_at=1)

        def upload(self, staged_, album_id, *, check_album):
            raise AssertionError("trickle upload should time out before upload")

        def record_error(self, code):
            pass

    gate = upload.Gate(1)
    links = UploadLinks(settings, lambda _: Svc(), gate, clock=Clock())
    made = links.create(Svc())  # type: ignore[arg-type]
    link_id = made["url"].rsplit("/", 1)[1]

    async def scenario():
        chunks = [PNG[i : i + 10] for i in range(0, len(PNG), 10)]
        sent_idx = 0
        responses: list[dict] = []

        async def receive():
            nonlocal sent_idx
            await anyio.sleep(0.05)  # faster than BODY_IDLE (1.0s), slower than BODY_DEADLINE (0.25s)
            if sent_idx < len(chunks):
                body = chunks[sent_idx]
                sent_idx += 1
                return {"type": "http.request", "body": body, "more_body": sent_idx < len(chunks)}
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            responses.append(message)

        scope = {
            "type": "http",
            "method": "PUT",
            "path": f"/{link_id}",
            "query_string": b"",
            "headers": [(b"content-length", str(len(PNG)).encode())],
        }
        started = time.monotonic()
        await links.app()(scope, receive, send)
        elapsed = time.monotonic() - started
        return responses, elapsed

    responses, elapsed = asyncio.run(scenario())
    assert responses[0]["status"] == 400
    assert elapsed < 1.0
    # Slot must be released cleanly after timeout.
    assert gate.try_acquire()
    gate.release()


def test_one_account_cannot_monopolize_both_global_upload_slots(tmp_path, monkeypatch):
    settings = make_settings(tmp_path, PHOTOS_PUBLIC_URL="https://example.com/photos")
    monkeypatch.setattr(uploads, "GATE_WAIT", 0.15)

    acct_a = SimpleNamespace(id="acct-a", email="a@example.com", created_at=1)
    acct_b = SimpleNamespace(id="acct-b", email="b@example.com", created_at=2)
    entered_a = threading.Event()
    release_a = threading.Event()
    b_succeeded = threading.Event()

    class Svc:
        def __init__(self, account):
            self.account = account

        def upload(self, staged_, album_id, *, check_album):
            if self.account.id == "acct-a":
                entered_a.set()
                release_a.wait(5)
            else:
                b_succeeded.set()
            return {"item": {"type": "photo"}, "already_in_library": False, "freshness": {}}

        def record_error(self, code):
            pass

    services = {"acct-a": Svc(acct_a), "acct-b": Svc(acct_b)}
    gate = upload.Gate(2)
    links = UploadLinks(settings, lambda account_id: services[account_id], gate, clock=Clock())
    link_a1 = links.create(services["acct-a"])["url"].rsplit("/", 1)[1]  # type: ignore[arg-type]
    link_a2 = links.create(services["acct-a"])["url"].rsplit("/", 1)[1]  # type: ignore[arg-type]
    link_b1 = links.create(services["acct-b"])["url"].rsplit("/", 1)[1]  # type: ignore[arg-type]

    async def put_file(link_id: str) -> int:
        sent = False
        status_code = 0

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": PNG, "more_body": False}
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]

        scope = {
            "type": "http",
            "method": "PUT",
            "path": f"/{link_id}",
            "query_string": b"",
            "headers": [(b"content-length", str(len(PNG)).encode())],
        }
        await links.app()(scope, receive, send)
        return status_code

    async def scenario():
        task_a1 = asyncio.create_task(put_file(link_a1))
        while not entered_a.is_set():
            await anyio.sleep(0.01)
        # While acct-a holds 1 global slot, acct-a's second upload must not take the 2nd global slot,
        # and acct-b's upload must succeed immediately using that 2nd global slot.
        task_a2 = asyncio.create_task(put_file(link_a2))
        task_b1 = asyncio.create_task(put_file(link_b1))
        status_b1 = await asyncio.wait_for(task_b1, 2.0)
        status_a2 = await asyncio.wait_for(task_a2, 2.0)
        release_a.set()
        status_a1 = await asyncio.wait_for(task_a1, 2.0)
        return status_a1, status_a2, status_b1

    status_a1, status_a2, status_b1 = asyncio.run(scenario())
    assert status_b1 == 201 and b_succeeded.is_set()
    assert status_a2 == 503
    assert status_a1 == 201
    # Both global slots must be free again.
    assert gate.try_acquire()
    assert gate.try_acquire()
    gate.release()
    gate.release()


def test_single_account_server_preserves_full_global_upload_concurrency(tmp_path):
    settings = make_settings(tmp_path, PHOTOS_PUBLIC_URL="https://example.com/photos")
    both_running = threading.Barrier(2, timeout=3.0)

    class Svc:
        account = None

        def upload(self, staged_, album_id, *, check_album):
            both_running.wait()
            return {"item": {"type": "photo"}, "already_in_library": False, "freshness": {}}

        def record_error(self, code):
            pass

    svc = Svc()
    gate = upload.Gate(2)
    links = UploadLinks(settings, lambda _: svc, gate, clock=Clock())
    link_1 = links.create(svc)["url"].rsplit("/", 1)[1]  # type: ignore[arg-type]
    link_2 = links.create(svc)["url"].rsplit("/", 1)[1]  # type: ignore[arg-type]

    async def put_file(link_id: str) -> int:
        sent = False
        status_code = 0

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": PNG, "more_body": False}
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]

        scope = {
            "type": "http",
            "method": "PUT",
            "path": f"/{link_id}",
            "query_string": b"",
            "headers": [(b"content-length", str(len(PNG)).encode())],
        }
        await links.app()(scope, receive, send)
        return status_code

    async def scenario():
        return await asyncio.gather(put_file(link_1), put_file(link_2))

    assert asyncio.run(scenario()) == [201, 201]


def test_single_named_default_account_server_preserves_full_upload_concurrency(tmp_path):
    """Production builds a named default Account even with zero further accounts; verify it gets both slots."""
    settings = make_settings(tmp_path, PHOTOS_PUBLIC_URL="https://example.com/photos")
    both_running = threading.Barrier(2, timeout=3.0)

    class Svc:
        account = accounts.default(settings)

        def upload(self, staged_, album_id, *, check_album):
            both_running.wait()
            return {"item": {"type": "photo"}, "already_in_library": False, "freshness": {}}

        def record_error(self, code):
            pass

    svc = Svc()
    gate = upload.Gate(2)
    links = UploadLinks(settings, lambda _: svc, gate, clock=Clock(), account_count=lambda: 1)
    link_1 = links.create(svc)["url"].rsplit("/", 1)[1]  # type: ignore[arg-type]
    link_2 = links.create(svc)["url"].rsplit("/", 1)[1]  # type: ignore[arg-type]

    async def put_file(link_id: str) -> int:
        sent = False
        status_code = 0

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": PNG, "more_body": False}
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]

        scope = {
            "type": "http",
            "method": "PUT",
            "path": f"/{link_id}",
            "query_string": b"",
            "headers": [(b"content-length", str(len(PNG)).encode())],
        }
        await links.app()(scope, receive, send)
        return status_code

    async def scenario():
        return await asyncio.gather(put_file(link_1), put_file(link_2))

    assert asyncio.run(scenario()) == [201, 201]


def test_thumb_cache_meta_failure_leaves_no_mismatched_pair_and_evicts_orphan_meta(tmp_path, monkeypatch):
    import photos_mcp.cache as cache_mod

    cache = ThumbCache(tmp_path / "cache", max_bytes=400)
    k1 = "AF1QipFAKEFAIL01"
    k2 = "AF1QipFAKEFAIL02"
    k3 = "AF1QipFAKEFAIL03"
    cache.put(k1, 400, b"old-jpeg-bytes", {"w": 1})
    assert cache.get(k1, 400) == (b"old-jpeg-bytes", {"w": 1})

    # Simulate failure on second atomic write (meta_path) during overwrite: must not return mismatched pair.
    real_write = cache_mod._atomic_write
    calls = 0

    def fail_meta(path: Path, data: bytes) -> None:
        nonlocal calls
        calls += 1
        if path.suffix == ".json":
            raise OSError("disk full")
        real_write(path, data)

    monkeypatch.setattr(cache_mod, "_atomic_write", fail_meta)
    cache.put(k1, 400, b"new-jpeg-bytes", {"w": 2})
    monkeypatch.setattr(cache_mod, "_atomic_write", real_write)
    assert cache.get(k1, 400) is None

    # Create an orphan .json file and verify eviction sweeps it.
    orphan_dir = tmp_path / "cache" / "AF1QipFAKEORPHAN"
    orphan_dir.mkdir(parents=True, exist_ok=True)
    orphan = orphan_dir / "400.json"
    orphan.write_text('{"w":9}')
    cache.put(k2, 400, b"x" * 300, {"w": 2})
    cache.put(k3, 400, b"y" * 300, {"w": 3})
    assert not orphan.exists()


def test_download_resume_verifies_changes_beyond_1mib_and_updates_on_full_restart(
    service, transport, clock, tmp_path, monkeypatch
):
    # > 1.5 MiB payload with no upstream ETag/Last-Modified.
    size = 1_600_000
    body_v1 = (b"A" * 1_100_000) + (b"B" * (size - 1_100_000))
    body_v2_late_change = (b"A" * 1_100_000) + (b"C" * (size - 1_100_000))
    links = DownloadLinks("https://example.com/photos", lambda _: service, clock=clock, directory=tmp_path / "spool")
    entry = _make_original_entry(links, service, transport, body_v1)
    path = _path_of(entry)
    calls = 0

    def stream(source, on_head, sink, stopped):
        nonlocal calls
        calls += 1
        data = body_v1 if calls == 1 else body_v2_late_change
        on_head(HttpResponse(200, {"content-type": "image/heif", "content-length": str(len(data))}, b""))
        if calls in (1, 3):
            sink(data[:1_300_000])
            raise PhotosError("upstream_error")
        sink(data)

    monkeypatch.setattr(service, "stream_media", stream)
    with TestClient(links.app()) as client:
        # Try 1: deliver 1.3 MiB of v1 then upstream breaks.
        r1 = client.get(path)
        assert r1.status_code == 200 and r1.content == body_v1[:1_300_000]
        etag = r1.headers["etag"]

        # Try 2: upstream changed bytes after 1.1 MiB (> 1 MiB) with no ETag -> resuming at 1.3 MiB MUST fail (404).
        r2 = client.get(path, headers={"range": "bytes=1300000-", "if-range": etag})
        assert r2.status_code == 404

        # Try 3: full restart (start=0) with v2 replaces verification checkpoints.
        r3 = client.get(path)
        assert r3.status_code == 200 and r3.content == body_v2_late_change[:1_300_000]

        # Try 4: resuming v2 now succeeds and yields exact v2 bytes.
        r4 = client.get(path, headers={"range": "bytes=1300000-", "if-range": r3.headers["etag"]})
        assert r4.status_code == 206 and (r3.content + r4.content) == body_v2_late_change


def test_thumb_cache_rejects_legacy_entry_without_digest_after_interrupted_overwrite(tmp_path, monkeypatch):
    import photos_mcp.cache as cache_mod

    cache = ThumbCache(tmp_path / "cache", max_bytes=10_000)
    k = "AF1QipFAKELEGACY1"
    jpeg_path, meta_path = cache._paths(k, 400)
    jpeg_path.parent.mkdir(parents=True, exist_ok=True)
    # Legacy cache entry on disk without _jpeg_sha256.
    jpeg_path.write_bytes(b"legacy-jpeg")
    meta_path.write_text('{"w":1}')

    # Simulate an interrupted overwrite where JPEG was replaced before meta failed and before cleanup ran.
    real_write = cache_mod._atomic_write

    def interrupt_meta(path: Path, data: bytes) -> None:
        if path.suffix == ".json":
            raise BaseException("simulated crash")
        real_write(path, data)

    monkeypatch.setattr(cache_mod, "_atomic_write", interrupt_meta)
    with pytest.raises(BaseException, match="simulated crash"):
        cache.put(k, 400, b"new-jpeg", {"w": 2})
    monkeypatch.setattr(cache_mod, "_atomic_write", real_write)

    # Reopen cache: legacy metadata without digest must NOT be paired with new JPEG.
    reopened = ThumbCache(tmp_path / "cache", max_bytes=10_000)
    assert reopened.get(k, 400) is None
    assert not jpeg_path.exists() and not meta_path.exists()


def test_thumb_cache_swallows_unlink_permission_error_on_rejected_entry(tmp_path, monkeypatch):
    cache = ThumbCache(tmp_path / "cache", max_bytes=10_000)
    k = "AF1QipFAKEPERM001"
    jpeg_path, meta_path = cache._paths(k, 400)
    jpeg_path.parent.mkdir(parents=True, exist_ok=True)
    jpeg_path.write_bytes(b"corrupt-jpeg")
    meta_path.write_text('{"w":1,"_jpeg_sha256":"0000"}')
    cache._total = 123

    real_unlink = Path.unlink

    def deny_unlink(self: Path, missing_ok: bool = False) -> None:
        if self in (jpeg_path, meta_path):
            raise PermissionError("read-only cache")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", deny_unlink)
    assert cache.get(k, 400) is None
    assert cache._total is None


def test_download_initial_nonzero_range_saves_upstream_validators(service, transport, clock, tmp_path, monkeypatch):
    data = b"\x00\x00\x00\x18ftypheic" + bytes(i % 251 for i in range(150_000))
    links = DownloadLinks("https://example.com/photos", lambda _: service, clock=clock, directory=tmp_path / "spool")
    entry = _make_original_entry(links, service, transport, data)
    path = _path_of(entry)
    calls = 0

    def stream(source, on_head, sink, stopped):
        nonlocal calls
        calls += 1
        etag = '"v1"' if calls == 1 else '"v2"'
        on_head(HttpResponse(200, {"content-type": "image/heif", "content-length": str(len(data)), "etag": etag}, b""))
        if calls == 1:
            sink(data[:50_000])
            raise PhotosError("upstream_error")
        sink(data)

    monkeypatch.setattr(service, "stream_media", stream)
    with TestClient(links.app()) as client:
        head = client.head(path)
        assert head.status_code == 200
        link_etag = head.headers["etag"]

        # First GET is a nonzero Range request (10,000..50,000) with upstream ETag "v1".
        r1 = client.get(path, headers={"range": "bytes=10000-", "if-range": link_etag})
        assert r1.status_code == 206 and r1.content == data[10_000:50_000]

        # Resume at 50,000 when upstream ETag changed to "v2" (even with matching prefix bytes) MUST fail (404).
        r2 = client.get(path, headers={"range": "bytes=50000-", "if-range": link_etag})
        assert r2.status_code == 404


def test_download_full_restart_rotates_etag_and_rejects_stale_if_range_206(
    service, transport, clock, tmp_path, monkeypatch
):
    data_v1 = b"\x00\x00\x00\x18ftypheic" + b"A" * 150_000
    data_v2 = b"\x00\x00\x00\x18ftypheic" + b"B" * 150_000
    assert len(data_v1) == len(data_v2)
    links = DownloadLinks("https://example.com/photos", lambda _: service, clock=clock, directory=tmp_path / "spool")
    entry = _make_original_entry(links, service, transport, data_v1)
    path = _path_of(entry)
    calls = 0

    def stream(source, on_head, sink, stopped):
        nonlocal calls
        calls += 1
        data = data_v1 if calls == 1 else data_v2
        on_head(HttpResponse(200, {"content-type": "image/heif", "content-length": str(len(data))}, b""))
        if calls in (1, 2):
            sink(data[:50_000])
            raise PhotosError("upstream_error")
        sink(data)

    monkeypatch.setattr(service, "stream_media", stream)
    with TestClient(links.app()) as client:
        # Try 1: interrupted download of v1 records ETag E1.
        r1 = client.get(path)
        assert r1.status_code == 200 and r1.content == data_v1[:50_000]
        etag_v1 = r1.headers["etag"]

        # Try 2: interrupted full restart of same-length v2 MUST rotate the client-facing ETag.
        r2 = client.get(path)
        assert r2.status_code == 200 and r2.content == data_v2[:50_000]
        etag_v2 = r2.headers["etag"]
        assert etag_v2 != etag_v1

        # Try 3: stale If-Range with E1 MUST NOT return 206 (must restart from byte 0 with 200, full v2).
        stale = client.get(path, headers={"range": "bytes=50000-", "if-range": etag_v1})
        assert stale.status_code == 200 and stale.content == data_v2
        etag_v3 = stale.headers["etag"]
        assert etag_v3 not in (etag_v1, etag_v2)

        # Link is now handed: stale If-Range and unconditional Range MUST return 404, while matching ETag gets 206.
        assert client.get(path, headers={"range": "bytes=50000-", "if-range": etag_v1}).status_code == 404
        assert client.get(path, headers={"range": "bytes=50000-"}).status_code == 404
        resumed = client.get(path, headers={"range": "bytes=50000-", "if-range": etag_v3})
        assert resumed.status_code == 206 and resumed.content == data_v2[50_000:]


@pytest.mark.parametrize("truncate_b", [True, False])
def test_overlapping_resume_verifies_full_previously_delivered_prefix(
    service, transport, clock, tmp_path, monkeypatch, truncate_b
):
    size = 800_000
    version_a = (b"P" * 300_000) + (b"A" * (size - 300_000))
    version_b = (b"P" * 300_000) + (b"B" * (size - 300_000))
    links = DownloadLinks("https://example.com/photos", lambda _: service, clock=clock, directory=tmp_path / "spool")
    entry = _make_original_entry(links, service, transport, version_a)
    path = _path_of(entry)
    calls = 0

    def stream(source, on_head, sink, stopped):
        nonlocal calls
        calls += 1
        on_head(HttpResponse(200, {"content-type": "image/heif", "content-length": str(size)}, b""))
        if calls == 1:
            sink(version_a[:600_000])
            raise PhotosError("upstream_error")
        if calls == 2:
            if truncate_b:
                sink(version_b[:400_000])
                raise PhotosError("upstream_error")
            sink(version_b)
            return
        sink(version_a)

    monkeypatch.setattr(service, "stream_media", stream)
    with TestClient(links.app()) as client:
        # 1. Version A delivers 600,000 bytes before failing.
        r1 = client.get(path)
        assert r1.status_code == 200 and r1.content == version_a[:600_000]
        etag = r1.headers["etag"]

        # 2. Overlapping resume at 100,000 gets Version B (differs at 300,000) -> MUST reject with 404 before sending.
        r2 = client.get(path, headers={"range": "bytes=100000-", "if-range": etag})
        assert r2.status_code == 404 and r2.content == b""

        # 3. Subsequent resume at 400,000 with Version A verifies full 600,000-byte prefix and yields exact Version A.
        r3 = client.get(path, headers={"range": "bytes=400000-", "if-range": etag})
        assert r3.status_code == 206 and (r1.content[:400_000] + r3.content) == version_a
