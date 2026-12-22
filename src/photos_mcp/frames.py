"""Still frames of a video, so a model can see what happens in it (``photos_video_frames``).

Only Google's own small MP4 rendition is decoded, never the file somebody sent, and only in ``frames_worker``, a
process that can do nothing but read it and answer. Needs the ``video`` extra (PyAV) and Linux on x86-64 or arm64
(``lockdown``): without the confinement there is no decoding.
"""

from __future__ import annotations

import contextlib
import importlib.util
import struct
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import BinaryIO

from . import lockdown
from .errors import PhotosError

MAX_FRAMES = 16
RENDITION_MAX_BYTES = 96 * 1024**2  # about half an hour of Google's 360p rendition
TIMEOUT = 45.0
FRAME_MAX_BYTES = 4 * 1024**2
ANSWER_MAX_BYTES = 16 * 1024**2  # what frames_worker may write (its OUTPUT_BYTES)
_ONE = threading.BoundedSemaphore(1)  # one decoder at a time: it is the server's only heavy CPU work


def available() -> bool:
    return lockdown.supported() and importlib.util.find_spec("av") is not None


def spread(count: int, start: float, end: float) -> list[float]:
    """``count`` moments, each in the middle of an equal part of the stretch from ``start`` to ``end``."""
    step = (end - start) / count
    return [round(start + (index + 0.5) * step, 2) for index in range(count)]


@contextlib.contextmanager
def turn() -> Iterator[None]:
    """One video at a time, from its download on: a queue of them would pile up files and threads."""
    if not _ONE.acquire(timeout=TIMEOUT):
        raise PhotosError("busy", log_detail="another video is being decoded")
    try:
        yield
    finally:
        _ONE.release()


def sample(video: BinaryIO, seconds: Sequence[float], max_px: int, directory: Path) -> list[bytes | None]:
    """A JPEG per moment (None where the video has no frame). ``directory`` holds the anonymous answer file."""
    video.flush()
    fd = video.fileno()
    command = [sys.executable, "-I", "-m", "photos_mcp.frames_worker", str(fd), str(max_px), *map(str, seconds)]
    # The answer goes to a file the worker can grow only so far, never to a pipe this process would have to hold.
    with tempfile.TemporaryFile(dir=directory) as answer:
        try:
            done = subprocess.run(
                command,
                pass_fds=(fd,),
                env={},
                stdin=subprocess.DEVNULL,
                stdout=answer,
                stderr=subprocess.DEVNULL,
                timeout=TIMEOUT,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise PhotosError("item_unavailable", log_detail="decoding the video took too long") from None
        if done.returncode != 0:
            raise PhotosError("item_unavailable", log_detail=f"video decoder ended with {done.returncode}")
        answer.seek(0)
        return _frames(answer.read(ANSWER_MAX_BYTES), len(seconds))


def _frames(data: bytes, count: int) -> list[bytes | None]:
    out: list[bytes | None] = []
    offset = 0
    for _ in range(count):
        if offset + 4 > len(data):
            raise PhotosError("item_unavailable", log_detail="video decoder answered short")
        (length,) = struct.unpack_from(">I", data, offset)
        offset += 4
        if length > FRAME_MAX_BYTES or offset + length > len(data):
            raise PhotosError("item_unavailable", log_detail="video decoder answered short")
        jpeg = data[offset : offset + length]
        if jpeg and not jpeg.startswith(b"\xff\xd8\xff"):
            raise PhotosError("item_unavailable", log_detail="video decoder answered something else than JPEG")
        out.append(jpeg or None)
        offset += length
    return out
