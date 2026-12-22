"""Static guard over the shipped source: the only changes it can make are album changes (create, add, remove,
delete), uploads (a new item from a file) and the trash (move items there and back; never emptied), it talks to
Google's hosts only (and, for a link a caller gives, to that public host through the guarded fetch), and echoes no
exception text. A new RPC, host or builder must be a deliberate change here."""

from __future__ import annotations

import ast
import re
from pathlib import Path

from photos_mcp import fetch, transport, upload
from photos_mcp.vendor.gpwc import album_payloads, payloads, trash_payloads

SRC = Path(__file__).resolve().parents[1] / "src" / "photos_mcp"
FILES = sorted(SRC.rglob("*.py"))
SOURCE = {path: path.read_text() for path in FILES}
ALL = "\n".join(SOURCE.values())

# Reads, swbisb (does the library already hold a file with this hash: an upload asks first) and zy0IHe (the trash).
READ_RPCS = {"lcxiM", "EzkLib", "EWgK9e", "Z5xsfc", "snAcKc", "VrseUb", "fDcn4b", "EzwWhf", "swbisb", "zy0IHe"}
# Album changes: create, add, add to a shared album, remove, remove from a shared album, delete an album.
ALBUM_RPCS = {"OXvT9d", "E1Cajb", "laUYf", "ycV3Nd", "LjmOue", "nV6Qv"}
# Making a media item from an uploaded file.
UPLOAD_RPCS = {"mdpdU"}
# Moving items to the trash and back (one RPC, two payloads).
TRASH_RPCS = {"XwAOJf"}
WRITE_RPCS = ALBUM_RPCS | UPLOAD_RPCS | TRASH_RPCS
# Every other RPC id gpwc 651aa268 and Google-Photos-Toolkit know (trash, archive, favourites, sharing,
# geo/description/timestamp edits, downloads, uploads, partner sharing, Drive import, locked folder, reorder).
OTHER_GPWC_RPCS = {
    "AQNOFd", "DaSgWe", "dnv2s", "e9T5je", "Es7fke", "EtUHOe", "F2A0H", "Ftfh0", "pLFTfd", "SusGud",
    "TLvKMb", "V8RKJ", "w7TP3c", "yCLA7", "nMFwOc", "StLnCe", "Pp2Xxe",
    "QD9nKf",
}  # fmt: skip
# Builders that must never exist: every change but the album ones, the upload and the trash, and the reads photos-mcp
# does not do.
WRITE_BUILDERS = {
    "EmptyTrash", "DeleteFromTrash", "SetFavorite", "UnFavorite", "SetArchive", "UnArchive",
    "SetItemTimestamp", "SetItemDescription", "SetItemGeoData", "DeleteItemGeoData", "AddItemsToNewAlbum",
    "GetDownloadToken", "CheckDownloadToken", "SaveSharedMediaToLibrary", "SavePartnerSharedMedia",
    "GetUnsupportedVideoDownloadUrl", "ImportMediaFromDrive", "GetPartnerSharedMedia", "GetSharedLinksPage",
    "MoveToLockedFolder", "RemoveFromLockedFolder", "SetAlbumItemOrder",
}  # fmt: skip
ALBUM_BUILDERS = {
    "CreateAlbum", "AddItemsToExistingAlbum", "AddItemsToExistingSharedAlbum", "RemoveItemsFromAlbum",
    "RemoveItemsFromSharedAlbum", "DeleteAlbum",
}  # fmt: skip


def _strings(path: Path) -> list[str]:
    return [
        n.value for n in ast.walk(ast.parse(SOURCE[path])) if isinstance(n, ast.Constant) and isinstance(n.value, str)
    ]


def test_transport_allowlist_is_exactly_the_read_rpcs():
    assert transport.RPC_ALLOWLIST == READ_RPCS


def test_the_write_allowlist_is_exactly_the_album_changes_the_upload_and_the_trash():
    assert transport.WRITE_RPC_ALLOWLIST == WRITE_RPCS
    assert not transport.WRITE_RPC_ALLOWLIST & transport.RPC_ALLOWLIST
    rpcids = set(re.findall(r'self\.rpcid = "([A-Za-z0-9]+)"', SOURCE[SRC / "vendor" / "gpwc" / "album_payloads.py"]))
    assert rpcids == ALBUM_RPCS
    assert set(re.findall(r'self\.rpcid = "([A-Za-z0-9]+)"', SOURCE[SRC / "upload.py"])) == UPLOAD_RPCS
    trash = SOURCE[SRC / "vendor" / "gpwc" / "trash_payloads.py"]
    assert set(re.findall(r'self\.rpcid = "([A-Za-z0-9]+)"', trash)) == TRASH_RPCS
    trash_builders = {
        name
        for name, obj in vars(trash_payloads).items()
        if isinstance(obj, type) and obj.__module__ == trash_payloads.__name__
    }
    assert trash_builders == {"MoveToTrash", "RestoreFromTrash"}
    # Into the trash (1) and back (3), nothing else: no permanent deletion or emptying.
    assert re.findall(r"self\.data = \[None, (\d), dedup_keys, \d\]", trash) == ["1", "3"]
    upload_builders = {
        name for name, obj in vars(upload).items() if isinstance(obj, type) and issubclass(obj, payloads.Payload)
    }
    assert upload_builders == {"Payload", "CommitUpload"}
    builders = {
        name
        for name, obj in vars(album_payloads).items()
        if isinstance(obj, type) and obj.__module__ == album_payloads.__name__
    }
    assert builders == ALBUM_BUILDERS


def test_album_changes_go_only_through_the_write_path():
    # The album builders are used by the service's album methods only, and only GoogleTransport.write sends them.
    for path in FILES:
        if "album_payloads" in SOURCE[path] and path.name not in ("album_payloads.py",):
            assert path.name == "client.py", path
        if "trash_payloads" in SOURCE[path] and path.name not in ("trash_payloads.py",):
            assert path.name == "client.py", path
    client = SOURCE[SRC / "client.py"]
    assert client.count("self._t.write(") == 1
    # The upload's change is made only by the service's upload, through the same single write.
    for path in FILES:
        if re.search(r"\bCommitUpload\b", SOURCE[path]):
            assert path.name in ("upload.py", "client.py"), path
        if "upload_bytes(" in SOURCE[path]:
            assert path.name in ("transport.py", "client.py"), path
    assert client.count("self._t.upload_bytes(") == 1
    write = SOURCE[SRC / "transport.py"].split("    def write(", 1)[1].split("\n    def ", 1)[0]
    assert "WRITE_RPC_ALLOWLIST" in write and "retries=0" in write


def test_every_payload_builder_uses_an_allowlisted_rpc():
    rpcids = set(re.findall(r'self\.rpcid = "([A-Za-z0-9]+)"', SOURCE[SRC / "vendor" / "gpwc" / "payloads.py"]))
    assert rpcids == READ_RPCS
    builders = {
        name
        for name, obj in vars(payloads).items()
        if isinstance(obj, type) and obj.__module__ == payloads.__name__ and name != "Payload"
    }
    # EzkLib carries three read builders: search, recently added (uploaded date) and favourites.
    assert len(builders) == len(READ_RPCS) + 2
    for name in builders:
        assert getattr(payloads, name).__mro__[1] is payloads.Payload


def test_no_other_rpc_id_literal_anywhere():
    for path in FILES:
        found = set(_strings(path)) & OTHER_GPWC_RPCS
        found |= {r for r in OTHER_GPWC_RPCS if re.search(rf"\b{r}\b", SOURCE[path])}
        assert not found, (path, found)


def test_no_other_write_builders_exist_or_are_imported():
    for name in WRITE_BUILDERS:
        assert not hasattr(payloads, name) and not hasattr(album_payloads, name), name
        assert not re.search(rf"\b{name}\b", ALL), name
    # Only the vendored subset is imported, never an installed gpwc with its write builders.
    for path in FILES:
        for node in ast.walk(ast.parse(SOURCE[path])):
            if isinstance(node, ast.ImportFrom) and node.level == 0:
                assert not (node.module or "").startswith("gpwc"), path
            elif isinstance(node, ast.Import):
                assert not any(alias.name.startswith("gpwc") for alias in node.names), path


def _url_hosts(path: Path) -> set[str]:
    hosts = set()
    for text in _strings(path):
        hosts |= set(re.findall(r"https?://([^/\"'\s?#]+)", text))
    return hosts


def test_only_allowlisted_hosts_appear_in_url_literals():
    hosts = set()
    for path in FILES:
        if path.name != "config.py":
            hosts |= _url_hosts(path)
    assert hosts <= {"photos.google.com", "github.com"}, hosts  # github.com: provenance links only


def test_config_names_hosts_only_as_examples_and_patterns():
    # The sign-in link settings: their validation patterns and the examples in their error messages.
    found = _url_hosts(SRC / "config.py")
    assert {h for h in found if not re.search(r"[\\(\[{|]", h)} <= {"example.com", "photos-mcp-login:8080"}, found


def test_the_login_client_reaches_only_the_login_service():
    # urllib.request and websockets appear only in login_client.py, and every URL it builds starts at
    # PHOTOS_LOGIN_URL (urllib.parse is only string handling).
    for path in FILES:
        imported = {
            alias.name for node in ast.walk(ast.parse(SOURCE[path])) if isinstance(node, ast.Import)
            for alias in node.names
        } | {
            node.module or "" for node in ast.walk(ast.parse(SOURCE[path]))
            if isinstance(node, ast.ImportFrom) and node.level == 0
        }  # fmt: skip
        if any(name.startswith(("urllib.request", "urllib.error", "websockets")) for name in imported):
            assert path.name == "login_client.py", path
    # login_client.py is signin-window's client plus two fixed account routes; the library's builds every URL from
    # its base (and the live view's from it too).
    text = SOURCE[SRC / "login_client.py"]
    assert "from signin_window.client import LoginClient as _Client" in text
    assert re.findall(r'self\.request\("(?:POST|DELETE)", f"([^"]*)"', text) == [
        "/accounts/{self._account(account)}/refresh",
        "/accounts/{self._account(account)}",
    ]
    import signin_window.client as library

    source = Path(library.__file__).read_text()
    assert re.findall(r"urllib\.request\.Request\(\s*(?:#[^\n]*\n\s*)?([^,]+),", source) == ["self.base + path"]
    assert 'url = "ws" + self.base[len("http") :] + f"/logins/' in source


def test_network_libraries_are_confined_to_the_transport_and_the_guarded_fetch():
    for path in FILES:
        tree = ast.parse(SOURCE[path])
        modules = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                modules.add(node.module.split(".")[0])
        assert not modules & {"requests", "httpx", "urllib3", "http", "aiohttp"}, path
        if "socket" in modules:
            assert path.name == "fetch.py", path  # only to resolve a link's host before it is checked and pinned
        if "curl_cffi" in modules:
            assert path.name in ("transport.py", "fetch.py"), path


def test_signed_media_hosts_are_reached_only_by_a_redirect_of_the_image_host_and_without_cookies():
    text = SOURCE[SRC / "transport.py"]
    assert text.count("SIGNED_MEDIA_HOSTS.match(") == 1 and text.count("_signed_media_url(") == 2  # def and redirect
    for good in ("video-downloads.googleusercontent.com", "rr2---sn-abc55-5p.googlevideo.com"):
        assert transport._signed_media_url(f"https://{good}/x") and not transport.host_allowed(f"https://{good}/x")
    for bad in (
        "http://video-downloads.googleusercontent.com/x",
        "https://video-downloads.googleusercontent.com:8443/x",
        "https://user@video-downloads.googleusercontent.com/x",
        "https://video-downloads.googleusercontent.com.evil.example/x",
        "https://evil.example/rr2---sn-abc.googlevideo.com",
        "https://googlevideo.com/x",
    ):
        assert not transport._signed_media_url(bad), bad


def test_the_video_decoder_runs_apart_from_the_session():
    frames = SOURCE[SRC / "frames.py"]
    assert "env={}" in frames and "pass_fds=(fd,)" in frames and "photos_mcp.frames_worker" in frames
    for path in FILES:  # nothing in the server's own process decodes video
        modules = {a.name for n in ast.walk(ast.parse(SOURCE[path])) if isinstance(n, ast.Import) for a in n.names}
        if "av" in modules or "import av" in SOURCE[path]:
            assert path.name == "frames_worker.py", path
        if "subprocess" in modules:
            assert path.name in ("frames.py", "session_export.py"), path
    worker = SOURCE[SRC / "frames_worker.py"]
    assert worker.index("lockdown.enter()") < worker.index("av.open(")
    assert worker.index("RLIMIT_FSIZE") < worker.index("av.open(")


def test_the_fetch_pins_every_request_to_a_checked_public_address():
    text = SOURCE[SRC / "fetch.py"]
    # One request per hop, each on a fresh session pinned to the address public_address() approved, https only,
    # no redirects followed by curl, no proxy from the environment, no cookies kept.
    assert text.count("session.get(") == 1 and text.count("session_factory(") == 1
    assert "host, current = check_link(current)" in text and "address = public_address(host, resolver)" in text
    assert re.search(r"session\.get\(\s*current,", text)  # the link rebuilt on the checked host
    needles = (
        "CurlOpt.RESOLVE: [pin]",
        'CurlOpt.PROTOCOLS_STR: "https"',
        'CurlOpt.REDIR_PROTOCOLS_STR: "https"',
        'CurlOpt.PROXY: ""',
        "CurlOpt.TIMEOUT_MS:",
        "trust_env=False",
        "allow_redirects=False",
        "discard_cookies=True",
    )
    for needle in needles:
        assert needle in text, needle
    assert "is_global" in text
    assert fetch.MAX_REDIRECTS <= 3


def test_only_get_and_post_and_post_only_to_batchexecute_and_the_upload_endpoint():
    text = SOURCE[SRC / "transport.py"]
    for verb in ("PUT", "PATCH", "DELETE"):
        assert not re.search(rf'"{verb}"', text), verb
    assert re.findall(r'self\._send\(\s*ctx, "(\w+)"', text) == ["POST", "POST", "GET"]  # batchexecute, upload, GETs
    assert "/data/batchexecute" in SOURCE[SRC / "vendor" / "gpwc" / "client.py"]
    # The upload POSTs go to the upload endpoint and to the session address Google gives for it, which must be the
    # same endpoint on the same host.
    assert upload.UPLOAD_PATH == "/_/upload/uploadmedia/interactive"
    assert transport.UPLOAD_URL == "https://photos.google.com" + upload.UPLOAD_PATH
    assert text.count("self._upload_post(") == 2  # both in upload_bytes, nowhere else
    body = text.split("    def upload_bytes(", 1)[1].split("\n    def ", 1)[0]
    assert re.findall(r"self\._upload_post\(\s*ctx,\s*(\w+),", body) == ["UPLOAD_URL", "target"]
    assert "parts.path != upload.UPLOAD_PATH" in body and "!= PAGE_HOST" in body


def test_tool_errors_carry_only_the_typed_payload():
    server = SOURCE[SRC / "server.py"]
    raises = re.findall(r"raise ToolError\((.*)\)", server)
    assert raises and all(arg.startswith('_json({"error":') for arg in raises), raises
    for path in (SRC / "server.py", SRC / "client.py", SRC / "errors.py", SRC / "uploads.py", SRC / "upload.py",
                 SRC / "fetch.py"):  # fmt: skip
        assert not re.search(r"str\(exc\)|\{exc\}|repr\(exc\)", SOURCE[path]), path


def test_no_cookie_or_token_writes():
    # Cookies are merged in memory only; nothing writes into the session directory.
    session = SOURCE[SRC / "session.py"]
    assert "write_text" not in session and "write_bytes" not in session and '"w"' not in session
