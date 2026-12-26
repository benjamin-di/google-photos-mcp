"""Short-lived, single-download links: JPEG copies, and items' own files, for clients that import by URL.

The token is the credential; no session, cookies or Google CDN URL leaves this server, and a restart revokes every
link. HEAD does not consume a link.

* A JPEG copy is made when the link is, and lives in bounded memory. One GET consumes it.
* An item's own file (``format=original``) is fetched when the link is opened: from Google into an anonymous file on
  disk (``Spool``), from which the client reads at its own pace while the rest arrives, so neither the size of a video
  nor a slow client costs memory. A complete download consumes the link; a broken one may be tried again
  (``ORIGINAL_TRIES``) until it expires, which is ``TTL`` after the last try that sent something. The uploaded file
  itself, whose bytes never change, may then be resumed where it broke off (``Range: bytes=N-``). That also holds
  once all of it was handed over, because its end may still be lost in buffers on the way; a new download does not.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import re
import secrets
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import anyio
import anyio.lowlevel
import anyio.to_thread
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from .client import MediaSource, PhotosService, check_ids
from .errors import PhotosError, invalid
from .transport import MEDIA_CONCURRENCY, HttpResponse, Stopped
from .uploads import _identity

log = logging.getLogger(__name__)

TTL = 600
MAX_LINKS = 128
MAX_BYTES = 64 * 1024**2
ORIGINAL_TRIES = 10  # over a slow route a large file takes several, each resuming the one before
DELIVERY_DEADLINE = 1800.0  # one download, from its GET to its last byte
# Originals being delivered at once: each holds a file of up to client.MEDIA_MAX_BYTES until its client has it. One
# account cannot take every place, nor every link.
MAX_RUNNING, ACCOUNT_RUNNING = 4, 2
ACCOUNT_LINKS = 40
# A client that takes nothing for this long is gone. Generous, because buffers on the way (kernels, a proxy, a tunnel)
# take megabytes at a time: at 0.3 Mbit/s they may take nothing for minutes while the client reads all along.
STALL = 300.0
RECHECK = 1.0  # a running download looks this often whether the account is still connected
PIECE = 256 * 1024
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}\Z")
RESUME = re.compile(r"bytes=([0-9]{1,15})-([0-9]{1,15})?\Z")
HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff"}
# An original is whatever somebody once uploaded: a browser must save it, never run it on this origin.
FILE_HEADERS = {**HEADERS, "Content-Security-Policy": "default-src 'none'; sandbox"}


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds")


def safe_mime(value: str | None) -> str:
    good = re.fullmatch(r"(image|video)/[a-z0-9.+-]{1,60}", value or "") and "svg" not in (value or "")
    return value if good and value else "application/octet-stream"


def safe_name(filename: str | None, fallback: str) -> str:
    name = re.sub(r"[^\w .()+-]", "_", (filename or "").strip())[-150:].strip(" .")
    return name or fallback


def disposition(name: str) -> str:
    plain = name.encode("ascii", "replace").decode().replace("?", "_")
    return f"attachment; filename=\"{plain}\"; filename*=UTF-8''{quote(name, safe='')}"


def _header(head: HttpResponse, name: str) -> str | None:
    value = head.headers.get(name)
    if value is None:
        for key, candidate in head.headers.items():
            if key.lower() == name:
                value = candidate
                break
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


@dataclass(frozen=True)
class Copy:
    account: str | None
    identity: tuple[int, str | None] | None
    jpeg: bytes  # empty for an item's own file, which is fetched when the link is opened
    filename: str
    expires: float
    revision: tuple[str, int] | None = None
    original: MediaSource | None = None  # where that file is; its address outlives the link
    size: int = 0
    mime: str = "image/jpeg"
    etag: str | None = None  # set when every download gives the same bytes, so that a broken one can be resumed
    handed: bool = False  # all of it was sent: only a rest may still be asked for
    upstream_etag: str | None = None
    upstream_last_modified: str | None = None
    upstream_content_type: str | None = None
    prefix_checkpoints: tuple[tuple[int, str], ...] = ()
    etag_rotated: bool = False

    def headers(self) -> dict[str, str]:
        return {**FILE_HEADERS, "Accept-Ranges": "bytes", "ETag": self.etag} if self.etag else FILE_HEADERS

    def resume_at(self, request: Request) -> int:
        """Where a download goes on: 0 for all of it. Only "the rest from here" is answered in part."""
        ranges, conditions = request.headers.getlist("range"), request.headers.getlist("if-range")
        asked = RESUME.fullmatch(ranges[0]) if len(ranges) == 1 else None
        allowed = ([self.etag],) if self.etag_rotated else ([], [self.etag])
        if self.etag is None or asked is None or conditions not in allowed:
            return 0
        start, end = int(asked[1]), asked[2]
        return start if end is None or int(end) >= max(start, self.size - 1) else 0


class AdmittedResponse(Response):
    """Retain account admission until the actual response bytes are sent."""

    def __init__(self, *args, guard, valid, **kwargs):
        super().__init__(*args, **kwargs)
        self.guard, self.valid = guard, valid

    async def __call__(self, scope, receive, send):
        try:
            with self.guard():
                if self.valid():
                    return await super().__call__(scope, receive, send)
        except PhotosError:
            pass
        await Response(status_code=404, headers=HEADERS)(scope, receive, send)


class Spool:
    """A file being received, readable while it grows. One writer (Google's side, in a worker thread), one reader."""

    def __init__(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._file = tempfile.TemporaryFile(dir=directory)  # noqa: SIM115  (closed by close())
        self._changed = threading.Condition()
        self.head: HttpResponse | None = None
        self.size = 0
        self.done = False
        self.error: PhotosError | None = None
        self._stopped = False

    def on_head(self, head: HttpResponse) -> None:
        with self._changed:
            if self._stopped:
                raise Stopped
            self.head = head
            self._changed.notify_all()

    def write(self, chunk: bytes) -> None:
        if self._stopped:
            raise Stopped
        view = memoryview(chunk)
        while view:
            written = os.pwrite(self._file.fileno(), view, self.size)
            view = view[written:]
            with self._changed:
                self.size += written
                self._changed.notify_all()

    def finish(self, error: PhotosError | None = None) -> None:
        with self._changed:
            self.done, self.error = True, error
            self._changed.notify_all()

    def stop(self) -> None:
        """The reader is gone: the writer ends at its next piece."""
        with self._changed:
            self._stopped = True
            self._changed.notify_all()

    def stopped(self) -> bool:
        return self._stopped

    def ready(self) -> bool:
        """Whether there is an answer to start (waits up to ``RECHECK``)."""
        with self._changed:
            return self._changed.wait_for(lambda: self.head is not None or self.done or self._stopped, RECHECK)

    def read(self, offset: int) -> bytes:
        """The next piece (waits up to ``RECHECK``); empty when there is none yet, or after the end."""
        with self._changed:
            self._changed.wait_for(lambda: self.size > offset or self.done or self._stopped, RECHECK)
            size = self.size
        return os.pread(self._file.fileno(), min(PIECE, size - offset), offset) if size > offset else b""

    def close(self) -> None:
        self._file.close()


_threads: anyio.CapacityLimiter | None = None


async def _in_thread(fn: Callable[..., Any], *args: Any) -> Any:
    """In worker threads of the downloads' own: they wait a lot, and must not take the ones the tools run in. Each
    delivery needs three at most (the fetch, the reading, the look at the account)."""
    global _threads
    if _threads is None:
        _threads = anyio.CapacityLimiter(3 * MAX_RUNNING)
    return await anyio.to_thread.run_sync(fn, *args, limiter=_threads)


class OriginalResponse:
    """Send one item's own file as it arrives from Google (an ASGI response)."""

    def __init__(
        self, *, copy: Copy, directory: Path, fetch, guard, valid, finished, begin=lambda: True, start: int = 0
    ) -> None:
        self.copy, self.directory, self.start = copy, directory, start
        self.sent, self.ended = 0, "the file could not be sent"
        self.fetch, self.guard, self.valid, self.finished = fetch, guard, valid, finished
        self.begin = begin
        self.answered = False
        self.upstream_etag: str | None = None
        self.upstream_last_modified: str | None = None
        self.upstream_content_type: str | None = None
        self._stream_hash = hashlib.sha256()
        self._hashed = 0
        self._next_checkpoint = PIECE
        self._checkpoints: list[tuple[int, str]] = []

    @property
    def prefix_checkpoints(self) -> tuple[tuple[int, str], ...]:
        out = list(self._checkpoints)
        if self._hashed and (not out or out[-1][0] != self._hashed):
            out.append((self._hashed, self._stream_hash.hexdigest()))
        return tuple(out)

    async def __call__(self, scope, receive, send) -> None:
        if not self.begin():
            await Response(status_code=503, headers={**HEADERS, "Retry-After": "30"})(scope, receive, send)
            return
        complete, began = False, time.monotonic()
        try:
            with self.guard():
                if self.valid():
                    complete = await self._deliver(scope, receive, send)
        except PhotosError:
            pass  # the account was disconnected
        finally:
            self.finished(complete)
            log.info(
                "download: an original %s (from byte %d, sent %d of %d bytes in %.0f s)",
                "was sent" if complete else f"ended early: {self.ended}",
                self.start,
                self.sent,
                self.copy.size - self.start,
                time.monotonic() - began,
            )
        if not self.answered:
            await Response(status_code=404, headers=HEADERS)(scope, receive, send)

    async def _deliver(self, scope, receive, send) -> bool:
        spool = Spool(self.directory)
        left = complete = False

        def run() -> None:
            try:
                self.fetch(spool)
                spool.finish()
            except PhotosError as exc:
                log.info("download: an original was not fetched (%s; %s)", exc.code, exc.log_detail or "-")
                spool.finish(exc)
            except Exception as exc:  # never echo exception text
                log.error("download: an original crashed (%s)", type(exc).__name__)
                spool.finish(PhotosError("internal_error"))

        def end(serving: anyio.CancelScope, why: str) -> None:
            nonlocal left
            self.ended = why
            left = True  # the server drops what is sent to a closed connection without a word: remember it here
            spool.stop()
            serving.cancel()

        async def gone(serving: anyio.CancelScope) -> None:
            while (await receive())["type"] != "http.disconnect":
                pass
            end(serving, "the client left")

        async def revoked(serving: anyio.CancelScope) -> None:
            # Beside the sending, which may itself be waiting for a client that reads nothing.
            while await _in_thread(self.valid):
                await anyio.sleep(RECHECK)
            end(serving, "the account was disconnected")

        try:
            async with anyio.create_task_group() as fetching:
                fetching.start_soon(_in_thread, run)
                try:
                    with anyio.move_on_after(DELIVERY_DEADLINE) as deadline:
                        async with anyio.create_task_group() as serving:
                            serving.start_soon(gone, serving.cancel_scope)
                            serving.start_soon(revoked, serving.cancel_scope)
                            try:
                                complete = await self._send(spool, lambda: left, scope, receive, send)
                            except TimeoutError:
                                self.ended = "the client took nothing for too long"
                            serving.cancel_scope.cancel()
                    if deadline.cancelled_caught:
                        self.ended = "it took too long"
                finally:
                    spool.stop()  # the fetching thread ends at its next piece, and only then does the group
        finally:
            spool.close()
        return complete

    def _hash_bytes(self, data: bytes) -> None:
        view = memoryview(data)
        pos = 0
        while pos < len(view):
            step = min(len(view) - pos, self._next_checkpoint - self._hashed)
            self._stream_hash.update(view[pos : pos + step])
            self._hashed += step
            pos += step
            if self._hashed == self._next_checkpoint:
                self._checkpoints.append((self._hashed, self._stream_hash.hexdigest()))
                self._next_checkpoint += PIECE

    async def _send(self, spool: Spool, left: Callable[[], bool], scope, receive, send) -> bool:
        """Whether the whole file was handed to a client that was still there."""
        while not await _in_thread(spool.ready):
            pass
        await anyio.lowlevel.checkpoint()  # a cancellation that came while a thread worked is delivered here
        if spool.head is None:
            busy = spool.error is not None and spool.error.code in ("busy", "blocked", "upstream_error")
            headers = {**HEADERS, "Retry-After": "30"} if busy else HEADERS
            self.answered = True
            await Response(status_code=503 if busy else 404, headers=headers)(scope, receive, send)
            return False
        length = int(spool.head.headers["content-length"])
        if length != self.copy.size:
            self.ended = "Google has another file now"  # it finished processing a video since, say
            return False
        upstream_etag = _header(spool.head, "etag")
        upstream_last_modified = _header(spool.head, "last-modified")
        upstream_content_type = safe_mime(spool.head.content_type)
        if self.start == 0:
            self.upstream_etag = upstream_etag
            self.upstream_last_modified = upstream_last_modified
            self.upstream_content_type = upstream_content_type
        else:
            if (
                (
                    self.copy.upstream_content_type is not None
                    and upstream_content_type != self.copy.upstream_content_type
                )
                or (self.copy.upstream_etag is not None and upstream_etag != self.copy.upstream_etag)
                or (
                    self.copy.upstream_last_modified is not None
                    and upstream_last_modified != self.copy.upstream_last_modified
                )
            ):
                self.ended = "Google has another file now"
                return False
            if not await self._verify_prefix(spool, left):
                return False
            self.upstream_etag = upstream_etag
            self.upstream_last_modified = upstream_last_modified
            self.upstream_content_type = upstream_content_type
        if not await _in_thread(self.valid) or left():
            return False
        headers = {
            **self.copy.headers(),
            "Content-Type": upstream_content_type,
            "Content-Disposition": disposition(self.copy.filename),
            "Content-Length": str(length - self.start),
        }
        if self.start:
            headers["Content-Range"] = f"bytes {self.start}-{length - 1}/{length}"
        raw = [(name.lower().encode(), value.encode("latin-1")) for name, value in headers.items()]
        self.answered = True
        await send({"type": "http.response.start", "status": 206 if self.start else 200, "headers": raw})
        offset = self.start
        while True:
            piece = await _in_thread(spool.read, offset)
            await anyio.lowlevel.checkpoint()
            if left():
                return False
            if not piece and spool.done and spool.size <= offset < length:
                self.ended = "Google's side broke"
                return False  # the unfinished answer closes the connection
            offset += len(piece)
            if piece or offset == length:
                # The declared length is the whole file: nobody waits for the fetching thread to wind up.
                with anyio.fail_after(STALL):
                    await send({"type": "http.response.body", "body": piece, "more_body": offset < length})
                self.sent += len(piece)
                if piece and self._hashed == offset - len(piece):
                    self._hash_bytes(piece)
            if offset == length:
                return not left()

    async def _verify_prefix(self, spool: Spool, left: Callable[[], bool]) -> bool:
        checkpoints = self.copy.prefix_checkpoints
        if not checkpoints:
            # First try had no recorded prefix; hash up to self.start so later hops can still verify.
            target = self.start
            expected_digest: str | None = None
        else:
            has_upstream_validator = self.copy.upstream_etag is not None or self.copy.upstream_last_modified is not None
            target, expected_digest = checkpoints[-1]
            if target < self.start and not has_upstream_validator:
                self.ended = "Google has another file now"
                return False
        # Read from 0 through max(target, self.start): verify expected_digest at target, and keep
        # self._stream_hash synced through self.start so multi-hop resumes continue recording checkpoints.
        verify_digest = hashlib.sha256()
        stop_at = max(target, self.start)
        offset = 0
        while offset < stop_at:
            piece = await _in_thread(spool.read, offset)
            await anyio.lowlevel.checkpoint()
            if left():
                return False
            if not piece:
                if spool.done and spool.size <= offset:
                    self.ended = "Google's side broke"
                    return False
                continue
            chunk = piece[: stop_at - offset]
            if offset < target:
                verify_digest.update(chunk[: target - offset])
            if offset < self.start:
                self._hash_bytes(chunk[: self.start - offset])
            offset += len(chunk)
        if expected_digest is not None and verify_digest.hexdigest() != expected_digest:
            self.ended = "Google has another file now"
            return False
        return True


class DownloadLinks:
    def __init__(
        self,
        public_url: str,
        service_for: Callable[[str | None], PhotosService],
        *,
        clock=time.time,
        revision_for=None,
        guard_for=None,
        directory: Path | None = None,
    ):
        self.public_url = public_url.rstrip("/")
        self.service_for = service_for
        self.clock = clock
        self.revision_for = revision_for or (lambda account: None)
        self.guard_for = guard_for or (lambda account: contextlib.nullcontext())
        self.directory = directory
        self.links: dict[str, Copy] = {}
        self.tries: dict[str, int] = {}  # downloads begun of an item's own file, per link
        self.running: set[str] = set()
        self.lock = threading.Lock()

    def create(self, svc: PhotosService, ids: list[str], max_px: int, format: str = "jpeg") -> dict[str, Any]:
        keys = check_ids(ids, 10)
        if isinstance(max_px, bool) or not isinstance(max_px, int) or not 256 <= max_px <= 4096:
            raise invalid("max_px must be between 256 and 4096")
        if format not in ("jpeg", "original"):
            raise invalid("format must be jpeg or original")
        if format == "original":
            return self._originals(svc, keys)
        items = []
        for key, result in zip(keys, svc.jpeg_copies(keys, max_px), strict=True):
            try:
                if isinstance(result, PhotosError):
                    raise result
                jpeg, info, _ = result
                filename = f"photo-{sum('error' not in item for item in items) + 1}.jpg"
                url, copy = self._link(svc, jpeg=jpeg, filename=filename, size=len(jpeg))
                items.append(
                    {
                        "id": key,
                        "url": url,
                        "filename": filename,
                        "expires_at": _iso(copy.expires),
                        "mime_type": "image/jpeg",
                        "size_bytes": len(jpeg),
                        "width": info["w"],
                        "height": info["h"],
                        "original": False,
                    }
                )
            except PhotosError as exc:
                # Keep successful copies usable even when another item cannot be exported.
                items.append({"id": key, "error": exc.payload()})
        return {
            "items": items,
            "next_step": (
                "Pass each url directly to a tool that imports files by URL (WhatsApp send_file: source_url). "
                "Do not open or preview it first: one GET consumes it. Links expire in 10 minutes. "
                "These are resized JPEG copies without original metadata, not original files. "
                "If sending fails before delivery, request a fresh link before retrying; "
                "never repeat an uncertain send."
            ),
        }

    def _originals(self, svc: PhotosService, keys: list[str]) -> dict[str, Any]:
        def head(source: MediaSource | PhotosError) -> tuple[str, int] | PhotosError:
            try:
                return source if isinstance(source, PhotosError) else svc.media_head(source)
            except PhotosError as exc:
                return exc

        sources = svc.media_sources(keys)
        with ThreadPoolExecutor(max_workers=MEDIA_CONCURRENCY, thread_name_prefix="media") as pool:
            heads = list(pool.map(head, sources))  # what a download would get now
        items: list[dict[str, Any]] = []
        for number, (key, source, answer) in enumerate(zip(keys, sources, heads, strict=True), start=1):
            try:
                if isinstance(answer, PhotosError) or isinstance(source, PhotosError):
                    raise answer if isinstance(answer, PhotosError) else source
                mime, size = answer
                same = size == source.size_bytes if source.size_bytes is not None else None
                name = safe_name(source.filename, f"{'video' if source.is_video else 'photo'}-{number}")
                if source.is_video and same is not True and mime == "video/mp4":
                    name = re.sub(r"\.[^.]{1,5}$", "", name) + ".mp4"
                url, copy = self._link(
                    svc, jpeg=b"", filename=name, size=size, mime=safe_mime(mime), original=source, fixed=same is True
                )
                items.append(
                    {
                        "id": key,
                        "url": url,
                        "filename": name,
                        "expires_at": _iso(copy.expires),
                        "mime_type": copy.mime,
                        "size_bytes": size,
                        "original": same,
                    }
                )
            except PhotosError as exc:
                if exc.code in ("blocked", "session_expired", "account_mismatch", "budget_exhausted") and not items:
                    raise
                items.append({"id": key, "error": exc.payload()})
        return {
            "items": items,
            "next_step": (
                "Each url downloads the file once, begun within 10 minutes; one that broke off may be repeated with "
                "the same url. Give it to the person, or straight to a tool that imports files by URL. The files keep "
                "their own metadata, usually with the place they were taken: for other people prefer format=jpeg, or "
                "ask first. original: false is Google's full-size MP4 of a video, not the uploaded file."
            ),
        }

    def _link(self, svc: PhotosService, *, fixed: bool = False, **fields: Any) -> tuple[str, Copy]:
        """``fixed``: every download gives the same bytes (the uploaded file, not something Google makes of it)."""
        now = self.clock()
        account = svc.account.id if svc.account else None
        token = secrets.token_urlsafe(32)
        etag = f'"{hashlib.sha256(token.encode()).hexdigest()[:32]}"' if fixed else None
        revision = self.revision_for(account)
        copy = Copy(account, _identity(svc), expires=now + TTL, revision=revision, etag=etag, **fields)
        with self.lock:
            self.links = {t: c for t, c in self.links.items() if c.expires > now or t in self.running}
            self.tries = {t: n for t, n in self.tries.items() if t in self.links}
            held = sum(len(c.jpeg) for c in self.links.values())
            open_ = [c.account for c in self.links.values() if not c.handed]
            mine = open_.count(account)
            if len(open_) >= MAX_LINKS or mine >= ACCOUNT_LINKS or held + len(copy.jpeg) > MAX_BYTES:
                raise PhotosError("busy", log_detail="download copies full")
            self.links[token] = copy
        return f"{self.public_url}/downloads/{token}", copy

    async def download(self, request: Request) -> Response:
        token = request.path_params["token"]
        if request.url.query or not TOKEN.fullmatch(token):
            return Response(status_code=404, headers=HEADERS)
        with self.lock:
            copy = self.links.get(token)
            # One being sent outlives its expiry: a client that comes back for the rest is told to wait, not 404.
            expired = copy is not None and copy.expires <= self.clock() and token not in self.running
            if copy is not None and (expired or (request.method == "GET" and not copy.original)):
                self.links.pop(token, None)
        start = copy.resume_at(request) if copy is not None and request.method == "GET" else 0
        if copy is None or expired or (copy.handed and not start):
            return Response(status_code=404, headers=HEADERS)
        try:
            svc = self.service_for(copy.account)
            if _identity(svc) != copy.identity or self.revision_for(copy.account) != copy.revision:
                return Response(status_code=404, headers=HEADERS)
        except PhotosError:
            return Response(status_code=404, headers=HEADERS)
        if copy.original and request.method == "GET":
            if start and start >= copy.size:
                return Response(status_code=416, headers={**HEADERS, "Content-Range": f"bytes */{copy.size}"})
            return self._original(token, copy, svc, start)
        return AdmittedResponse(
            b"" if request.method == "HEAD" else copy.jpeg,
            guard=lambda: self.guard_for(copy.account),
            valid=lambda: (
                _identity(self.service_for(copy.account)) == copy.identity
                and self.revision_for(copy.account) == copy.revision
            ),
            media_type=copy.mime,
            headers={
                **(copy.headers() if copy.original else HEADERS),
                "Content-Disposition": disposition(copy.filename),
                "Content-Length": str(copy.size),
            },
        )

    def _original(self, token: str, copy: Copy, svc: PhotosService, start: int) -> OriginalResponse:
        def begin() -> bool:
            with self.lock:
                running = [self.links[t].account for t in self.running if t in self.links]
                now = self.links.get(token)  # it may have been used up since the request came in
                if (
                    now is None
                    or token in self.running
                    or now.expires <= self.clock()
                    or (now.handed and not start)
                    or (start > 0 and now.etag != copy.etag)
                    or len(running) >= MAX_RUNNING
                    or running.count(copy.account) >= ACCOUNT_RUNNING
                ):
                    return False
                if (
                    start == 0
                    and now.etag is not None
                    and (now.upstream_content_type is not None or bool(now.prefix_checkpoints))
                ):
                    new_etag = f'"{secrets.token_hex(16)}"'
                    while new_etag == now.etag:
                        new_etag = f'"{secrets.token_hex(16)}"'
                    response.copy = replace(now, etag=new_etag, etag_rotated=True)
                else:
                    response.copy = now
                self.tries[token] = self.tries.get(token, 0) + 1
                self.running.add(token)
                return True

        def fetch(spool: Spool) -> None:
            assert copy.original is not None

            def stopped() -> bool:
                # Asked before every request to Google: the look beside the sending is up to RECHECK late.
                return spool.stopped() or not self._current(copy)

            svc.stream_media(copy.original, spool.on_head, spool.write, stopped)

        def finished(complete: bool) -> None:
            with self.lock:
                self.running.discard(token)
                now = self.links.get(token)
                if now is None:
                    return
                if (complete and not now.etag) or self.tries.get(token, 0) >= ORIGINAL_TRIES:
                    del self.links[token]
                elif response.sent or complete:
                    expires = max(now.expires, self.clock() + TTL)
                    updates: dict[str, Any] = {"expires": expires, "handed": now.handed or complete}
                    if start == 0 or now.upstream_content_type is None:
                        updates["upstream_etag"] = response.upstream_etag
                        updates["upstream_last_modified"] = response.upstream_last_modified
                        updates["upstream_content_type"] = response.upstream_content_type
                    if start == 0:
                        updates["etag"] = response.copy.etag
                        updates["etag_rotated"] = response.copy.etag_rotated
                        updates["prefix_checkpoints"] = response.prefix_checkpoints
                    elif response.prefix_checkpoints:
                        prev_max = now.prefix_checkpoints[-1][0] if now.prefix_checkpoints else 0
                        if response.prefix_checkpoints[-1][0] > prev_max:
                            updates["prefix_checkpoints"] = response.prefix_checkpoints
                    self.links[token] = replace(now, **updates)

        assert self.directory is not None
        response = OriginalResponse(
            copy=copy,
            directory=self.directory,
            fetch=fetch,
            guard=lambda: self.guard_for(copy.account),
            valid=lambda: self._current(copy),
            finished=finished,
            begin=begin,
            start=start,
        )
        return response

    def _current(self, copy: Copy) -> bool:
        try:
            same = _identity(self.service_for(copy.account)) == copy.identity
        except PhotosError:
            return False
        return same and self.revision_for(copy.account) == copy.revision

    def app(self) -> Starlette:
        return Starlette(routes=[Route("/{token}", self.download, methods=["GET", "HEAD"])])
