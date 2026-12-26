"""Exercise the installed command over real stdio with disposable paths only."""

import asyncio
import base64
import json
import shutil
import sysconfig
from io import BytesIO

import pytest
from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from PIL import Image

from photos_mcp import server


def local(tmp_path, *args, **env):
    command = shutil.which("google-photos-mcp", path=sysconfig.get_path("scripts"))
    assert command
    return Client(
        StdioTransport(
            command=command,
            args=list(args),
            env={
                "PHOTOS_STATE_DIR": str(tmp_path / "state"),
                "PHOTOS_SESSION_DIR": str(tmp_path / "session"),
                "GOOGLE_PHOTOS_EXPECTED_EMAIL": "you@example.com",
                **env,
            },
        )
    )


def test_demo_stdio(tmp_path):
    async def run():
        async with local(tmp_path, "--demo", PHOTOS_DAILY_WRITE_BUDGET="invalid") as client:
            tools = await client.list_tools()
            assert {t.name for t in tools} == {"photos_search", "photos_contact_sheet", "photos_view", "photos_show"}
            assert all(t.annotations.read_only_hint and not t.annotations.open_world_hint for t in tools)
            search = await client.call_tool("photos_search", {"query": "sunsets"})
            items = search.structured_content["items"]
            assert len(items) == 9 and search.structured_content["demo"]
            assert not (await client.call_tool("photos_search", {"query": "zebra"})).structured_content["items"]
            ids = [item["id"] for item in items]
            sheet = await client.call_tool("photos_contact_sheet", {"ids": ids})
            assert [item["id"] for item in json.loads(sheet.content[0].text)["legend"]] == ids
            assert Image.open(BytesIO(base64.b64decode(sheet.content[1].data))).size == (792, 792)
            view = await client.call_tool("photos_view", {"ids": ids[:1], "max_px": 256})
            assert Image.open(BytesIO(base64.b64decode(view.content[1].data))).size == (256, 256)
            picks = [{"id": key, "note": "Dusk"} for key in ids[::3]]
            shown = await client.call_tool("photos_show", {"items": picks})
            assert [i["id"] for i in shown.structured_content["items"]] == ids[::3]
            assert all(i["note"] == "Dusk" and "url" not in i for i in shown.structured_content["items"])
            assert set(shown.meta["photos/view"]["thumbs"]) == set(ids[::3])
            assert "ui/initialize" in (await client.read_resource("ui://photos/view.html"))[0].text
            for name, args in [
                ("photos_view", {"ids": ["../session"]}),
                ("photos_show", {"items": [{"id": "fake-unknown"}]}),
                ("photos_contact_sheet", {"ids": ids * 4}),
                ("photos_search", {"query": "sunset", "limit": 0}),
            ]:
                assert (await client.call_tool(name, args, raise_on_error=False)).is_error

    asyncio.run(run())
    assert not list(tmp_path.iterdir())


def test_demo_search_allowlist_and_hints_stdio(tmp_path):
    async def run():
        async with local(tmp_path, "--demo") as client:
            for query in (
                "sunset",
                "sunsets",
                "  SUNSET  ",
                "sunset photos",
                "  My\tSunset\nPhotos  ",
                "photos of sunsets",
                "sunset pictures",
            ):
                res = await client.call_tool("photos_search", {"query": query})
                data = res.structured_content
                assert data["demo"] is True
                assert len(data["items"]) == 9
                assert data["next_cursor"] is None
                assert "hint" not in data

            limited = (
                await client.call_tool("photos_search", {"query": "sunset photos", "limit": 3})
            ).structured_content
            assert len(limited["items"]) == 3
            assert "hint" not in limited

            hints = set()
            for query, forbidden in (
                ("sunsets in Japan", "Japan"),
                ("no sunsets", "no sunsets"),
                ("sunsets without boats", "boats"),
                ("lighthouse", "lighthouse"),
                ("sun", "sun "),
                ("sunset glow", "glow"),
                ("   ", "   "),
            ):
                res = await client.call_tool("photos_search", {"query": query})
                data = res.structured_content
                assert data["demo"] is True
                assert data["items"] == []
                assert data["next_cursor"] is None
                hint = data.get("hint")
                assert isinstance(hint, str) and hint
                assert "sunset" in hint.lower()
                assert "photos_contact_sheet" in hint
                assert forbidden not in hint
                hints.add(hint)
            assert len(hints) == 1

            for bad_args in (
                {"query": ""},
                {"query": "sunset " + "x" * 200},
                {"query": "sunset", "limit": 0},
            ):
                assert (await client.call_tool("photos_search", bad_args, raise_on_error=False)).is_error

    asyncio.run(run())
    assert not list(tmp_path.iterdir())


def test_demo_show_fallback_content_stdio(tmp_path):
    async def run():
        async with local(tmp_path, "--demo") as client:
            tools = {t.name: t for t in await client.list_tools()}
            show_meta = tools["photos_show"].meta or {}
            assert "ui://photos/view.html" in json.dumps(show_meta)

            pick_ids = ["demo-004", "demo-009", "demo-002"]
            picks = [
                {"id": "demo-004", "note": "Fourth"},
                {"id": "demo-009", "note": "Ninth"},
                {"id": "demo-002", "note": "Second"},
            ]
            shown = await client.call_tool("photos_show", {"items": picks, "title": "Top three"})

            structured = shown.structured_content
            assert structured["kind"] == "photos"
            assert structured["demo"] is True
            assert structured["title"] == "Top three"
            assert [item["id"] for item in structured["items"]] == pick_ids
            assert [item["n"] for item in structured["items"]] == [1, 2, 3]
            assert [item["note"] for item in structured["items"]] == ["Fourth", "Ninth", "Second"]
            assert all("url" not in item for item in structured["items"])

            thumbs = (shown.meta or {}).get("photos/view", {}).get("thumbs", {})
            assert set(thumbs) == set(pick_ids)
            assert all(value.startswith("data:image/jpeg;base64,") for value in thumbs.values())

            assert len(shown.content) == 2
            assert shown.content[0].type == "text"
            assert json.loads(shown.content[0].text) == structured

            assert shown.content[1].type == "image"
            assert shown.content[1].mime_type == "image/jpeg"
            fallback_jpeg = base64.b64decode(shown.content[1].data)
            with Image.open(BytesIO(fallback_jpeg)) as img:
                assert img.format == "JPEG"
                assert img.size == (530, 530)

            expected_sheet = await client.call_tool("photos_contact_sheet", {"ids": pick_ids})
            assert shown.content[1].data == expected_sheet.content[1].data

            reordered_sheet = await client.call_tool("photos_contact_sheet", {"ids": sorted(pick_ids)})
            assert shown.content[1].data != reordered_sheet.content[1].data

            for bad_items in (
                [],
                [{"id": "demo-004"}, {"id": "demo-004"}],
                [{"id": f"demo-{i:03}"} for i in range(1, 10)] + [{"id": "demo-001"}],
            ):
                assert (await client.call_tool("photos_show", {"items": bad_items}, raise_on_error=False)).is_error

    asyncio.run(run())
    assert not list(tmp_path.iterdir())


def test_read_only_stdio(tmp_path):
    async def run():
        async with local(tmp_path, "--transport", "stdio", "--read-only", PHOTOS_DAILY_WRITE_BUDGET="999") as client:
            tools = await client.list_tools()
            assert all(t.annotations.read_only_hint for t in tools)
            assert {t.name for t in tools} - {"photos_video_frames"} == {
                "photos_status",
                "photos_canary",
                "photos_search",
                "photos_get",
                "photos_list",
                "photos_albums",
                "photos_on_this_day",
                "photos_view",
                "photos_show",
                "photos_contact_sheet",
            }
            status = (await client.call_tool("photos_status", {})).structured_content
            assert status["changes"] == [] and status["budgets"]["write_daily"] == 0
            assert status["session"]["state"] == "session_unavailable"
            for name, args in [
                ("photos_upload", {"data": "ZmFrZQ=="}),
                ("photos_upload_link", {}),
                ("photos_album_create", {"title": "fake-album"}),
                ("photos_delete", {"ids": ["fake-item"]}),
            ]:
                denied = await client.call_tool(name, args, raise_on_error=False)
                assert denied.is_error and "Unknown tool" in denied.content[0].text

    asyncio.run(run())
    assert not (tmp_path / "state" / "uploads").exists()


@pytest.mark.parametrize(
    "args", [["--demo", "--read-only"], ["--demo", "--transport", "http"], ["--read-only", "--transport", "http"]]
)
def test_local_only(args):
    with pytest.raises(SystemExit) as error:
        server._main(args)
    assert error.value.code == 2


def test_demo_never_initialises_an_account(monkeypatch):
    monkeypatch.setattr(server.Settings, "from_env", lambda: pytest.fail("opened account configuration"))
    calls = []
    monkeypatch.setattr(server.FastMCP, "run", lambda self, **kwargs: calls.append(kwargs["transport"]))
    server._main(["--demo"])
    assert calls == ["stdio"]


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("PHOTOS_PUBLIC_URL", "https://example.com"),
        ("PHOTOS_LOGIN_URL", "http://photos-mcp-login:8080"),
        ("PHOTOS_DEFAULT_LOGIN_URL", "http://photos-default-login:8080"),
        ("PHOTOS_TRUSTED_ACCOUNT_HEADER", "X-Account"),
    ],
)
def test_read_only_rejects_hosted_settings(monkeypatch, tmp_path, name, value):
    monkeypatch.setenv(name, value)
    monkeypatch.setenv("PHOTOS_LOGIN_TOKEN", "fake-" * 8)
    monkeypatch.setenv("PHOTOS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("GOOGLE_PHOTOS_EXPECTED_EMAIL", "you@example.com")
    with pytest.raises(server.StartupConfigError, match="read-only"):
        server._main(["--read-only"])
    assert not list(tmp_path.iterdir())
