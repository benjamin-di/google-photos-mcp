"""Local MCP demo. The only data source is a packaged grid of original illustrations."""

from __future__ import annotations

import base64
import json
from io import BytesIO
from pathlib import Path
from typing import Annotated, Any

import mcp_types
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.tools import ToolResult
from fastmcp.utilities.types import Image
from PIL import Image as PILImage
from pydantic import Field

from . import __version__, images
from .server import LOCAL, VIEW_HTML, VIEW_META, VIEW_URI, Limit, Pick

# Row-major order in sunsets.jpg. IDs never become paths or URLs.
DATES = ("08-31", "08-24", "08-19", "08-10", "07-31", "07-22", "07-09", "06-25", "06-08")
DATES_BY_ID = {f"demo-{i:03}": f"2025-{day}T19:30:00" for i, day in enumerate(DATES, 1)}


def _photos() -> dict[str, bytes]:
    photos = {}
    with PILImage.open(Path(__file__).with_name("sunsets.jpg")) as grid:
        size = grid.width // 3
        for i, key in enumerate(DATES_BY_ID):
            x, y = (i % 3) * size, (i // 3) * size
            out = BytesIO()
            grid.crop((x, y, x + size, y + size)).save(out, "JPEG", quality=90)
            photos[key] = out.getvalue()
    return photos


def _labels(ids: list[str]) -> list[dict[str, Any]]:
    if len(set(ids)) != len(ids) or not all(key in DATES_BY_ID for key in ids):
        raise ToolError("Use distinct demo IDs returned by photos_search.")
    return [{"n": n, "id": key, "taken_at": DATES_BY_ID[key], "type": "photo"} for n, key in enumerate(ids, 1)]


def _text(data: dict[str, Any]) -> mcp_types.TextContent:
    return mcp_types.TextContent(type="text", text=json.dumps(data))


def create_demo() -> FastMCP:
    photos = _photos()
    mcp = FastMCP(
        "photos-demo",
        version=__version__,
        mask_error_details=True,
        instructions="This is a demo with nine synthetic sunsets. Search for sunset, compare the numbered "
        "contact sheet, then call photos_show with your picks and short notes. Never imply these are personal photos.",
    )

    @mcp.tool(annotations=LOCAL)
    def photos_search(query: Annotated[str, Field(min_length=1, max_length=200)], limit: Limit = 20) -> dict[str, Any]:
        """Search the sample set. Only 'sunset' and 'sunsets' match."""
        ids = list(photos)[:limit] if query.strip().casefold() in {"sunset", "sunsets"} else []
        return {"demo": True, "items": _labels(ids), "next_cursor": None}

    @mcp.tool(annotations=LOCAL)
    def photos_contact_sheet(ids: Annotated[list[str], Field(min_length=1, max_length=9)]) -> ToolResult:
        """Compare the synthetic sunsets in a single numbered JPEG."""
        labels = _labels(ids)
        sheet, width, height = images.contact_sheet([images.Tile(i, photos[key]) for i, key in enumerate(ids, 1)])
        legend = [{"n": item["n"], "id": item["id"], "date": item["taken_at"][:10]} for item in labels]
        return ToolResult(
            content=[
                _text({"demo": True, "legend": legend, "width": width, "height": height}),
                Image(data=sheet, format="jpeg").to_image_content(),
            ]
        )

    @mcp.tool(annotations=LOCAL)
    def photos_view(
        ids: Annotated[list[str], Field(min_length=1, max_length=4)],
        max_px: Annotated[int, Field(ge=256, le=1568)] = 1024,
    ) -> ToolResult:
        """Inspect up to four sample images."""
        content = []
        for label in _labels(ids):
            jpeg, width, height = images.to_jpeg(photos[label["id"]], max_px)
            content.extend(
                [
                    _text(dict(label, demo=True, width=width, height=height)),
                    Image(data=jpeg, format="jpeg").to_image_content(),
                ]
            )
        return ToolResult(content=content)

    @mcp.resource(VIEW_URI, name="photos-view", mime_type="text/html;profile=mcp-app", app={"prefersBorder": False})
    def photos_view_card() -> str:
        return VIEW_HTML

    @mcp.tool(annotations=LOCAL, app={"resourceUri": VIEW_URI, "visibility": ["model", "app"]})
    def photos_show(
        items: Annotated[list[Pick], Field(min_length=1, max_length=9)],
        title: Annotated[str | None, Field(max_length=80)] = None,
    ) -> ToolResult:
        """Present the chosen illustrations with captions. Demo cards have no account links."""
        labels = _labels([item.id for item in items])
        for label, pick in zip(labels, items, strict=True):
            label["note"] = pick.note
        thumbs = {p.id: "data:image/jpeg;base64," + base64.b64encode(photos[p.id]).decode("ascii") for p in items}
        return ToolResult(
            structured_content={"kind": "photos", "demo": True, "title": title or "Demo sunsets", "items": labels},
            meta={VIEW_META: {"thumbs": thumbs}},
        )

    return mcp
