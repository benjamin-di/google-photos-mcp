"""Decode stills of a small H.264 video made here, through the server's own confined decoder (offline image smoke)."""

import io
import sys
import tempfile
from pathlib import Path

import av
from PIL import Image

from photos_mcp import frames

directory = Path(sys.argv[1])
if not frames.available():
    raise SystemExit("photos_video_frames is not available in this image")
with tempfile.TemporaryFile(dir=directory) as video:
    with av.open(video, "w", format="mp4") as container:
        stream = container.add_stream("libx264", rate=10)
        codec = stream.codec_context
        codec.width, codec.height, codec.pix_fmt = 320, 240, "yuv420p"
        for n in range(40):
            picture = Image.new("RGB", (320, 240), (0, 0, 250) if n < 20 else (0, 250, 0))
            container.mux(stream.encode(av.VideoFrame.from_image(picture)))
        container.mux(stream.encode())
    stills = frames.sample(video, [0.5, 3.5], 256, directory)
seen = [Image.open(io.BytesIO(still)).getpixel((9, 9)) for still in stills if still]
if len(seen) != 2 or seen[0][2] < 200 or seen[1][1] < 200:
    raise SystemExit(f"wrong stills: {seen}")
print("video stills: ok")
