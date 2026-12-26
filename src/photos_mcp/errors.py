"""The error taxonomy (README "Errors"). Removal errors can also carry mutation evidence.

Exception text never reaches a tool result: every message a model sees comes from the
fixed ``NEXT_STEP`` table below (plus, for ``invalid_argument``, our own validation text).
"""

from __future__ import annotations

from typing import Any

NEXT_STEP: dict[str, str] = {
    "session_unavailable": (
        "The Google session snapshot is missing or unreadable. Open My connections with photos_connect "
        "and reconnect, or publish a fresh snapshot; check photos_status later. Do not retry in a loop."
    ),
    "session_expired": (
        "Google rejected the session. Open My connections with photos_connect and reconnect. "
        "Retry once photos_status shows a newer generation."
    ),
    "account_mismatch": (
        "The session belongs to a different Google account. Stop and tell the operator; this "
        "is never corrected automatically."
    ),
    "blocked": (
        "Google pushed back (rate limit, /sorry or captcha). No Google calls until the breaker "
        "closes (photos_status shows when). Do not retry now."
    ),
    "consent_required": "Google wants a consent screen confirmed. Retry once photos_status shows a newer generation.",
    "stale_token": (
        "Google rejected the request token even after a refresh. Retry in a few minutes; if it "
        "persists, the web API changed and the operator must update photos-mcp."
    ),
    "schema_changed": (
        "Google's response format changed and this tool cannot read it. Tell the operator "
        "(README: schema_changed); other tools may still work."
    ),
    "media_session_required": (
        "Google did not serve this image to the session. Other items may work; if it repeats, "
        "the operator should refresh the session snapshot (it needs the image host's cookies)."
    ),
    "item_unavailable": "This item could not be fetched (deleted, not in this library, or not an image). Skip it.",
    "budget_exhausted": (
        "The daily Google request budget is spent. It resets at midnight in the server's budget time "
        "zone (photos_status: budgets.resets_at)."
    ),
    "busy": "Another request to Google is still running. Retry in a few seconds.",
    "connection_changed": (
        "The captured connection is unavailable, changed, or does not support conditional operations. "
        "Keep the captured items and inspect the original connection; do not substitute a new binding."
    ),
    "upstream_error": "Google or the network failed after retries. Retry in a minute.",
    "invalid_argument": "Fix the arguments and call again.",
    "invalid_cursor": (
        "This cursor belongs to another query, source or album, or is malformed. Start again without a cursor."
    ),
    "cursor_expired": "This cursor expired. Start again without a cursor and skip ids you already have.",
    "internal_error": "photos-mcp failed unexpectedly. Retry once; if it repeats, tell the operator.",
    "outcome_unknown": (
        "The change may or may not have reached Google (the connection failed after it was sent). Do not repeat "
        "it blindly: for an album change list the album (photos_list source=album) or photos_albums; for an upload, "
        "photos_list(source=recently_added) shows whether it arrived (sending the same file again adds no copy)."
    ),
    "refused": (
        "Google refused the change and nothing was changed (for example an album this account cannot edit). Tell "
        "the person; do not retry."
    ),
    "shared_album": (
        "Other people are in this album and would see the photos, so nothing was added to it. Show the person the "
        "photos and name the album; only once they agree, call photos_album_add_shared with its id and title. For an "
        "upload: add it to the library first (no album_id), then the same."
    ),
    "host_not_allowed": (
        "This server fetches files only from the hosts its operator listed, and this link leads elsewhere. Nothing "
        "was added. Give the file as data, or give the person a page to add it themselves (photos_upload_link)."
    ),
    "upload_limited": (
        "Too many upload links were made for this account in the last hour. Give the person the newest link, or try "
        "again later."
    ),
    "fetch_failed": (
        "The link could not be fetched (no answer, an error page, or too slow). Check that it opens the file "
        "itself, or give the file another way (photos_upload_link). Nothing was added."
    ),
    "not_signed_in": (
        "This person's Google account is not connected here, or Google ended its session. Call photos_connect and "
        "give the person the link it returns: they sign in to Google themselves there. Retry after they have."
    ),
    "connection_disconnected": (
        "This person's Photos connection is disconnected or its removal needs confirmation. "
        "Ask them to open My connections in their browser, sign in and reconnect or retry disconnect there. "
        "Do not retry account tools until they have restored the connection."
    ),
    "account_not_connected": (
        "This person has no Google Photos account on this server. Nothing was done. Tell them to ask the operator "
        'to add one (README "Accounts"); then photos_connect gives them a link to sign in. Do not retry until then.'
    ),
    "connect_unavailable": (
        "Sign-in links are not offered for this account: the operator keeps its session. Tell the operator."
    ),
    "connect_limited": (
        "Too many sign-in links were made for this account in the last hour. Give the person the newest link, or "
        "try again later."
    ),
}

LOCAL_NEXT_STEP: dict[str, str] = {
    "session_unavailable": (
        "The Google session snapshot is missing or unreadable. Check PHOTOS_SESSION_DIR or export a fresh "
        "session snapshot with photos-mcp-session, then check photos_status. Do not retry in a loop."
    ),
    "session_expired": (
        "Google rejected the session. Sign in again if needed and export a fresh session snapshot with "
        "photos-mcp-session. Retry once photos_status shows a newer generation."
    ),
}

NEXT_STEP_BY_REASON: dict[tuple[str, str], str] = {
    ("budget_exhausted", "writes_disabled"): (
        "Library changes are disabled on this server (PHOTOS_DAILY_WRITE_BUDGET is 0). "
        "Do not retry. Only the operator should decide whether to enable changes."
    ),
}

RETRYABLE = frozenset({"busy", "upstream_error", "stale_token", "internal_error"})


class PhotosError(Exception):
    """A classified failure. ``log_detail`` is for logs only and must not carry secrets."""

    def __init__(
        self,
        code: str,
        detail: str | None = None,
        *,
        log_detail: str | None = None,
        album: dict[str, Any] | None = None,
        reason: str | None = None,
    ) -> None:
        if code not in NEXT_STEP:
            raise ValueError(f"unknown error code {code}")
        if reason is not None and (code, reason) not in NEXT_STEP_BY_REASON:
            raise ValueError(f"unknown error reason {reason} for {code}")
        super().__init__(code)
        self.code = code
        self.detail = detail  # only for invalid_argument: our own validation text
        self.log_detail = log_detail
        self.album = album  # shared_album only: {id, title, count}, the title being other people's text
        self.reason = reason
        self.mutation: dict[str, Any] | None = None

    def at_mutation(self, phase: str) -> PhotosError:
        """Clone with evidence from the tracked operation, never from the error code alone."""
        if phase not in {"before_write", "write_attempted", "read_back"}:
            raise ValueError("Invalid mutation phase")
        error = PhotosError(
            self.code,
            self.detail,
            log_detail=self.log_detail,
            album=self.album,
            reason=self.reason,
        )
        error.mutation = {"phase": phase, "definitely_unsent": phase == "before_write"}
        return error

    def payload(self, *, connect_available: bool = True) -> dict[str, Any]:
        if self.reason is not None:
            next_step = NEXT_STEP_BY_REASON[(self.code, self.reason)]
        elif not connect_available and self.code in LOCAL_NEXT_STEP:
            next_step = LOCAL_NEXT_STEP[self.code]
        else:
            next_step = NEXT_STEP[self.code]
        if self.code == "invalid_argument" and self.detail:
            next_step = f"{self.detail}. {next_step}"
        result = {"code": self.code, "next_step": next_step, "retryable": self.code in RETRYABLE}
        if self.album is not None:
            result["album"] = dict(self.album)
        if self.mutation is not None:
            result["mutation"] = dict(self.mutation)
            if not self.mutation["definitely_unsent"]:
                result["retryable"] = False
                result["next_step"] = (
                    "The change may have applied. Do not repeat it automatically. Observe the exact items "
                    "under the original connection; an unavailable or incomplete listing proves nothing."
                )
        return result


def invalid(detail: str) -> PhotosError:
    return PhotosError("invalid_argument", detail)
