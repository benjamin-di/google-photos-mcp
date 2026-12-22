"""Decode still frames of one video, in a process of its own (started by ``frames.sample`` only).

A video decoder is a large parser, and the server holds a whole Google account. So decoding happens here: an empty
environment, bounded memory, CPU time and output, the video opened for reading only, and, once everything is loaded,
a system-call filter (``lockdown``) under which even a decoder taken over by a crafted video can only read the video
and write the answer: no file, no socket, no other process.

``python -m photos_mcp.frames_worker FD MAX_PX SECONDS...`` answers, per requested second, a 4-byte
big-endian length and that many bytes of JPEG (length 0: no frame there).
"""

from __future__ import annotations

import io
import os
import resource
import struct
import sys

MEMORY_BYTES = 1024**3
OUTPUT_BYTES = 16 * 1024**2  # stdout is a file (frames.sample): the largest answer
CPU_SECONDS = 30


def frame_at(container, stream, second: float):
    """The last frame shown at ``second``: seek to the keyframe before it, then decode up to it."""
    # In the stream's own ticks: as seconds, a frame due exactly now could round to just after it.
    due = (stream.start_time or 0) + round(second / stream.time_base)
    container.seek(due, stream=stream, backward=True)
    shown = None
    for frame in container.decode(stream):
        if frame.pts is not None and shown is not None and frame.pts > due:
            break
        shown = frame
    return shown


def jpeg_of(frame, max_px: int) -> bytes:
    image = frame.to_image(threads=1)  # the filter allows no more
    if frame.rotation:  # a phone's upright video is stored on its side, with this turn beside it
        image = image.rotate(frame.rotation, expand=True)
    image.thumbnail((max_px, max_px))
    buffer = io.BytesIO()
    image.convert("RGB").save(buffer, format="JPEG", quality=85)
    return buffer.getvalue()


def main(argv: list[str]) -> int:
    fd, max_px, seconds = int(argv[0]), int(argv[1]), [float(value) for value in argv[2:]]
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY_BYTES, MEMORY_BYTES))
    resource.setrlimit(resource.RLIMIT_CPU, (CPU_SECONDS, CPU_SECONDS))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_FSIZE, (OUTPUT_BYTES, OUTPUT_BYTES))
    source = open(f"/proc/self/fd/{fd}", "rb", buffering=0)  # noqa: SIM115  (its own descriptor, for reading only)
    os.close(fd)
    import av

    from photos_mcp import lockdown

    jpeg_of(av.VideoFrame(16, 16, "yuv420p"), max_px)  # Pillow and PyAV load parts of themselves on first use
    out = sys.stdout.buffer
    resource.setrlimit(resource.RLIMIT_NOFILE, (0, 0))
    lockdown.enter()
    # Google's rendition is MP4; naming the format keeps every other demuxer out (some open further files).
    with av.open(source, mode="r", format="mp4") as container:
        stream = container.streams.video[0]
        stream.codec_context.thread_count = 1
        for second in seconds:
            jpeg = b""
            try:
                frame = frame_at(container, stream, second)
                if frame is not None:
                    jpeg = jpeg_of(frame, max_px)
            except (av.FFmpegError, ValueError):
                jpeg = b""
            out.write(struct.pack(">I", len(jpeg)) + jpeg)
    out.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
