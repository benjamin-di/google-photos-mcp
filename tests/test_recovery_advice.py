"""Recovery advice at the MCP tool boundary: local vs hosted session errors and disabled vs spent budgets."""

from __future__ import annotations

import json

import pytest
from test_accounts import make_settings
from test_albums import ALBUM, key
from test_albums import google as google
from test_albums import svc as svc
from test_connect import LINK_ENV, FakeLogin
from test_server import _call, _list, run

from photos_mcp.connections_auth import ConnectionsConfig
from photos_mcp.errors import NEXT_STEP, PhotosError
from photos_mcp.server import Accounts, create_server


def _error_from(result) -> dict:
    assert result.is_error
    return json.loads(result.content[0].text)["error"]


def _hosted_server(tmp_path, *, service=None):
    settings = make_settings(
        tmp_path,
        **LINK_ENV,
        PHOTOS_DEFAULT_LOGIN_URL="http://photos-default-login:8080",
    )
    connections = ConnectionsConfig(
        "https://identity.example.com",
        "photos-ui",
        settings.public_url,
        {"subject-one": settings.default_account},
        "photos-users",
        settings.state_dir,
    )
    login = FakeLogin()
    if service is None:
        registry = Accounts.from_settings(settings, login=login)
    else:
        registry = Accounts(service, settings, login=login)
    return create_server(registry, login=login, connections=connections)


def test_local_server_missing_snapshot_gives_local_recovery_without_photos_connect(tmp_path):
    settings = make_settings(tmp_path)
    server = create_server(Accounts.from_settings(settings))
    tool_names = {tool.name for tool in run(_list(server))}
    assert "photos_connect" not in tool_names

    result = run(_call(server, "photos_search", {"query": "sunset"}, raise_on_error=False))
    error = _error_from(result)
    assert error["code"] == "session_unavailable"
    assert error["retryable"] is False
    assert "photos_connect" not in error["next_step"]
    assert "My connections" not in error["next_step"]
    assert "photos-mcp-session" in error["next_step"]


def test_local_server_session_expired_gives_local_recovery_without_photos_connect(service, transport):
    transport.responses["EzkLib"] = PhotosError("session_expired", log_detail="private-cookie-detail")
    server = create_server(service)
    tool_names = {tool.name for tool in run(_list(server))}
    assert "photos_connect" not in tool_names

    result = run(_call(server, "photos_search", {"query": "sunset"}, raise_on_error=False))
    text = result.content[0].text
    error = _error_from(result)
    assert error["code"] == "session_expired"
    assert error["retryable"] is False
    assert "private-cookie-detail" not in text
    assert "photos_connect" not in error["next_step"]
    assert "My connections" not in error["next_step"]
    assert "photos-mcp-session" in error["next_step"]
    assert "photos_status" in error["next_step"]


@pytest.mark.parametrize("code", ["session_unavailable", "session_expired"])
def test_hosted_server_session_errors_keep_photos_connect_recovery(tmp_path, service, transport, code):
    transport.responses["EzkLib"] = PhotosError(code, log_detail="private-hosted-detail")
    server = _hosted_server(tmp_path, service=service)
    tool_names = {tool.name for tool in run(_list(server))}
    assert "photos_connect" in tool_names

    result = run(_call(server, "photos_search", {"query": "sunset"}, raise_on_error=False))
    text = result.content[0].text
    error = _error_from(result)
    assert error["code"] == code
    assert error["retryable"] is False
    assert "private-hosted-detail" not in text
    assert error["next_step"] == NEXT_STEP[code]
    assert "photos_connect" in error["next_step"]


def test_zero_write_budget_reports_changes_disabled_without_midnight_retry(svc, google):
    svc.state.write_budget = 0
    server = create_server(svc)

    result = run(_call(server, "photos_album_create", {"title": "Synthetic album"}, raise_on_error=False))
    error = _error_from(result)
    assert google.writes == []
    assert error["code"] == "budget_exhausted"
    assert error["retryable"] is False
    assert "disabled" in error["next_step"].lower()
    assert "PHOTOS_DAILY_WRITE_BUDGET" in error["next_step"]
    assert "midnight" not in error["next_step"].lower()
    assert "resets_at" not in error["next_step"]


def test_zero_write_budget_on_removal_preserves_before_write_mutation_metadata(svc, google):
    svc.state.write_budget = 0
    server = create_server(svc)

    result = run(_call(server, "photos_album_remove", {"album_id": ALBUM, "ids": [key(1)]}, raise_on_error=False))
    error = _error_from(result)
    assert google.writes == []
    assert error["code"] == "budget_exhausted"
    assert error["retryable"] is False
    assert error["mutation"] == {"phase": "before_write", "definitely_unsent": True}
    assert "disabled" in error["next_step"].lower()
    assert "midnight" not in error["next_step"].lower()


def test_real_write_budget_exhaustion_retains_midnight_reset_guidance(svc, google):
    svc.state.write_budget = 1
    svc.state.take("write", 1)
    server = create_server(svc)

    result = run(_call(server, "photos_album_create", {"title": "Synthetic album"}, raise_on_error=False))
    error = _error_from(result)
    assert google.writes == []
    assert error["code"] == "budget_exhausted"
    assert error["retryable"] is False
    assert error["next_step"] == NEXT_STEP["budget_exhausted"]
    assert "midnight" in error["next_step"].lower()
    assert "budgets.resets_at" in error["next_step"]


def test_real_rpc_budget_exhaustion_retains_midnight_reset_guidance(service, transport):
    service.state.rpc_budget = 1
    service.state.take("rpc", 1)
    transport.responses["EzkLib"] = lambda _payload: service.state.take("rpc", 1)
    server = create_server(service)

    result = run(_call(server, "photos_search", {"query": "sunset"}, raise_on_error=False))
    error = _error_from(result)
    assert error["code"] == "budget_exhausted"
    assert error["retryable"] is False
    assert error["next_step"] == NEXT_STEP["budget_exhausted"]
    assert "midnight" in error["next_step"].lower()


def test_log_detail_is_not_parsed_or_leaked_for_budget_errors(service, transport):
    transport.responses["EzkLib"] = PhotosError("budget_exhausted", log_detail="write budget 0 spent secret-token")
    server = create_server(service)

    result = run(_call(server, "photos_search", {"query": "sunset"}, raise_on_error=False))
    text = result.content[0].text
    error = _error_from(result)
    assert "secret-token" not in text
    assert error["code"] == "budget_exhausted"
    assert error["next_step"] == NEXT_STEP["budget_exhausted"]


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        ("session_unavailable", None),
        ("session_expired", None),
        ("budget_exhausted", None),
        ("budget_exhausted", "writes_disabled"),
    ],
)
def test_possible_commit_no_repeat_override_wins_over_recovery_advice(svc, google, code, reason):
    before = svc._album_state

    def readback(album, **fresh):
        if google.writes:
            raise PhotosError(code, log_detail="private-after-write", reason=reason)
        return before(album, **fresh)

    svc._album_state = readback
    server = create_server(svc)

    result = run(_call(server, "photos_album_remove", {"album_id": ALBUM, "ids": [key(1)]}, raise_on_error=False))
    text = result.content[0].text
    error = _error_from(result)
    assert "private-after-write" not in text
    assert error["code"] == code
    assert error["retryable"] is False
    assert error["mutation"] == {"phase": "read_back", "definitely_unsent": False}
    assert "Do not repeat" in error["next_step"]


def test_unknown_error_reason_is_rejected():
    with pytest.raises(ValueError, match="unknown error reason"):
        PhotosError("budget_exhausted", reason="arbitrary-text")


@pytest.mark.parametrize("code", ["busy", "upstream_error", "stale_token", "internal_error"])
def test_transient_errors_preserve_retryable_flag(service, transport, code):
    transport.responses["EzkLib"] = PhotosError(code, log_detail="private-transient")
    server = create_server(service)

    result = run(_call(server, "photos_search", {"query": "sunset"}, raise_on_error=False))
    text = result.content[0].text
    error = _error_from(result)
    assert "private-transient" not in text
    assert error == {"code": code, "next_step": NEXT_STEP[code], "retryable": True}
