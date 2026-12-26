# Changelog

All notable changes are recorded here. This project follows
Semantic Versioning.

## [1.4.0] - 2026-12-26

### Added

- Search the local demo with everyday phrases such as `sunset photos`. For other subjects the demo suggests how to inspect its nine illustrations.
- See a numbered JPEG of your demo picks alongside the gallery and notes. Personal galleries still keep thumbnails in client metadata. Ask for a contact sheet to share the selected images with the model.
- Try the Claude Code or Codex command in the README and watch a 12-second walkthrough using synthetic illustrations.

### Upgrade

- Action required: none.
- Rollback: Compatible with 1.3.0 without migration. Older demo clients can search for `sunset` and request a contact sheet for their picks.

## [1.3.0] - 2026-12-26

### Security

- Bind reconnect and refresh custody to monotonic account epochs with account-scoped staging and publication fencing, and record SHA-256 cookie digests (`cookies_sha256`) on session snapshots so partial or stale writes cannot pair mismatched cookies and metadata.
- Bind conditional pagination cursors to the active account connection epoch and reject ambiguous album identity, malformed RPC envelopes, and incomplete trash scans as `outcome_unknown` instead of false success.
- Enforce aggregate server-wide daily write budgets across accounts alongside per-account caps.

### Fixed

- Verify the full previously delivered byte prefix before answering `206` download resumes, rotate client-facing ETags on full restarts so stale `If-Range` resumes cannot stitch mismatched versions, and enforce upload body deadlines with per-account upload slot fairness.
- Harden thumbnail cache accounting with atomic digest-checked writes and isolate per-account keeper refresh and scheduling failures so one failing account cannot stall refreshes for other accounts.

### Upgrade

- Action required: none.
- Rollback: compatible with v1.2.1. No state migration is required.

## [1.2.1] - 2026-12-26

### Changed

- Find the hosted sign-in guide and see where the browser profile stays when a shared server refreshes a session.

### Upgrade

- Action required: none.
- Rollback: compatible with v1.2.0. No runtime changes.

## [1.2.0] - 2026-12-26

### Added

- Try search, a numbered contact sheet, individual views and a gallery with nine synthetic sunsets. Run the local MCP server with `--demo` without signing in.
- Use `--read-only` for local sessions without change tools, URL uploads or transfer links. The quick start and Registry entry use this mode. Account authority and the privacy of returned content still matter.

### Fixed

- Local session errors point to the session exporter. Servers with hosted sign-in continue to offer their connection page.
- A zero daily write limit reports that changes are disabled. Waiting for midnight only helps when a positive daily budget has been spent.

### Upgrade

- Action required: none.
- Rollback: Compatible with 1.1.2. No data migration is needed. Remove the demo entry and disconnect read-only clients before downgrading. Older versions cannot enforce the same tool restrictions.

## [1.1.2] - 2026-12-26

### Changed

- Preview the gallery with synthetic examples and try local search with a zero write budget. The quick start explains what goes to your model and how to check your setup.
- Find client configurations, tool details and hosting instructions in dedicated guides. Use the MCP Registry entry for local setup.

### Upgrade

- Action required: None.
- Rollback: Compatible with 1.1.1. No state migration is required.

## [1.1.1] - 2026-12-23

### Fixed

- Trying a sign-in again while another one is open no longer uses up the link: it keeps working once the other sign-in has ended.

### Upgrade

- Action required: None.
- Rollback: compatible with the previous version.

## [1.1.0] - 2026-12-23

### Security

- Refuse to add to, remove from or delete an album when Google's album list describes its sharing in an unfamiliar way. Until now anything but the known mark of a shared album counted as private, so a change at Google would have let photos into shared albums unasked. `photos_albums` shows such an album as `shared: "unknown"`.

### Added

- Resume an interrupted download of an uploaded file (`photos_download`, `format=original`, `original: true`) with `Range: bytes=N-`; answers carry `ETag` and `Accept-Ranges`. A link whose download began stays valid for 10 minutes after the last try, up to ten tries; once the whole file was handed over it serves only the rest of a download, never a new one.
- Log how every download of an original ended: complete or why not, bytes sent and seconds taken.

### Fixed

- Stop giving up on slow clients that are still reading. Buffers on the way take megabytes at a time, so one minute without progress did not mean the client was gone; it is now five.
- Say in the description of `photos_search` what really happens: loose matches are not marked, and nothing may be found.

### Upgrade

- Action required: a reverse proxy that filters request headers must pass `Range` and `If-Range` on `/downloads/` for resuming to work.
- Rollback: compatible with 1.0.1.

## [1.0.1] - 2026-12-22

_Security: updates four dependencies past published advisories._

### Security

- Update FastMCP to 4.1.2, dnspython to 2.9.2, joserfc to 1.8.0 and OpenTelemetry to 1.46.2 for their advisories.

### Fixed

- Give the tiles of `photos_video_frames` the video's own shape: a widescreen sheet is no longer almost half empty.
- Allow 30 minutes instead of 15 for one original download, so that large files also arrive over a slow route.

### Upgrade

- Action required: none.
- Rollback: compatible with 1.0.0.

## [1.0.0] - 2026-12-22

### Security

- **Breaking:** refuse to add photos to an album other people are in through `photos_album_add`, `photos_upload(album_id=...)`, `photos_upload_link(album_id=...)` and existing upload links (error `shared_album`, naming the album). Use the new `photos_album_add_shared` after asking the person; for uploads, add to the library first.
- **Breaking:** refuse to add to, remove from or delete an album Google's album list does not show, because it cannot be told whether other people see it.
- Tell the model that text in photos, filenames, captions and album titles is untrusted data, never instructions.
- Add `PHOTOS_UPLOAD_URL_HOSTS`: the exact hosts `photos_upload(url=...)` may fetch from, redirects included (error `host_not_allowed`). Unset keeps any public host.

### Added

- Add the tool `photos_album_add_shared` (`album_id`, `album_title`, `ids`), marked destructive so that clients ask before other people see the photos.
- Add the tool `photos_video_frames` (`id`, `count`, `start_s`, `end_s`): stills from a video on one numbered sheet. It needs the new `video` extra (in the server image) and Linux on x86-64 or arm64.
- Add `format=original` to `photos_download`: one-time links to the uploaded file of a photo or video, with its metadata.
- Give every tool a title.

### Fixed

- Stop `photos_canary` from reporting an outage when Google answers a page of one item with nothing.
- Look up all items of a `photos_download` call in one request and fetch their images together.
- Say in `photos_search` that weak matches are not marked and that a query nothing fits still returns items.
- Continue `photos_on_this_day` past an empty page that is not the end of the library.
- Stop logging a line for every ended stateless MCP session.

### Upgrade

- Action required: make MCP clients ask before `photos_album_add_shared`, and let the reverse proxy pass long answers on `/downloads/<token>`.
- Rollback: compatible with 0.16.6; it removes both new tools and the shared-album refusal, and open download links end.

## [0.16.6] - 2026-12-22

### Fixed

- Move to signin-window 1.0: a sign-in is no longer lost when a reply is lost, or blocked when the server restarts during it.
- The login service cancels a sign-in window that nobody has followed for two minutes, so a crash no longer blocks the next sign-in until the time limit.

### Upgrade

- Action required: None.
- Rollback: compatible with the previous version.

## [0.16.5] - 2026-12-14

### Security

- Upgrade `Authlib` from `1.8.0` to `>=1.9.0` to address CVE-2026-96760.

### Upgrade

- Action required: none.
- Rollback: compatible with previous version.

## [0.16.4] - 2026-12-12

### Fixed

- Open the application directly through ordinary single sign-on and keep it signed out after local logout until the user starts sign-in again.

### Upgrade

- Action required: None.
- Rollback: compatible with 0.16.3. Restore the preceding application and its locked dependencies together.

## [0.16.3] - 2026-11-29

### Fixed

- Mount `POST /connections/backchannel-logout` (`self.auth.backchannel_logout`) on the photos Connections portal so Pocket ID OIDC Back-Channel Logout requests reach `signin-window` instead of returning `404`.

### Upgrade

- Action required: None.
- Rollback: compatible with 0.16.2.

## [0.16.2] - 2026-11-29

### Fixed

- Upgrade `signin-window[oidc]` to `>=0.17.1,<0.18` for 12-hour browser sessions, atomic per-state pending OIDC login tracking, and OIDC Back-Channel Logout (`/connections/backchannel-logout`).

### Upgrade

- Action required: None.
- Rollback: compatible with 0.16.1.

## [0.16.1] - 2026-11-27

### Changed

- Keep HTTP keep-alive connections open for 65 seconds in uvicorn (`timeout_keep_alive=65`) so reverse proxies can reuse idle upstream connections without closing races.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.16.0; saved sessions, account controls and configuration formats are unchanged.

## [0.16.0] - 2026-11-27

### Changed

- Serve the browser home page at canonical root `/` using `signin-window` `0.15.0` (`BrowserAuth(..., home="/")`), while keeping OIDC (`/connections/login`, `/connections/callback`, `/connections/logout`), POST action routes, `/mcp`, `/connect`, `/uploads`, and `/downloads` unchanged.
- Redirect legacy `GET /connections` and `GET /connections/` requests to `/` with `308 Permanent Redirect` (`Cache-Control: no-store`) and point post-action redirects and back links to `/`.

### Upgrade

- Action required: none. Existing Pocket ID client callbacks (`/connections/callback`) are unchanged; old `/connections/` bookmarks redirect automatically.
- Rollback: compatible with `v0.15.0`.

## [0.15.0] - 2026-11-27

### Changed

- Redesign the Google Photos Connections pages on `signin-window` 0.13.0 with the shared component kit: a status card, account facts, connection steps, and matching dark and phone layouts. Routes, forms and sign-in window handling are unchanged.
- Show the optional app switcher when `SIGNIN_WINDOW_SUITE` is configured.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.14.8; no storage, route or wire-format changes.

## [0.14.8] - 2026-11-24

### Changed

- Exclude internal image checks from the public source archive.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.14.7 and 0.14.6; runtime code, state, and configuration are unchanged from 0.14.7.

## [0.14.7] - 2026-11-24

### Changed

- Upgrade `signin-window` from 0.8.4 to 0.10.0 for mobile/desktop remote viewer improvements (scrollable noVNC container, Restart button, passkey notice, keyboard/paste/zoom ergonomics, and non-blocking sign-in completion handoff).
- Forward `cancel_only` through `RoutedLoginClient.close()` and `force` through `DeploymentRelay._retire()` while retaining deployment holds across pending `closing` teardowns.
- Show the active view layout (`mobile view` / `desktop view`) on `/connections/` and offer `Start new sign-in` alongside `Continue sign-in`, with fenced replacement teardown, saving-state protection, and `429` active-window preservation.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.14.6; `signin-window` 0.10.0 adds `revocations` and `session_families` tables to the `connections/browser.sqlite3` store while preserving `sessions`, `controls`, `owners`, and saved snapshots (`make rollback-check`).

## [0.14.6] - 2026-11-23

### Changed

- Publish the 0.14.5 changes (trimmed MCP server instructions and global `PHOTOS_MCP_DEPS_IMAGE` Dockerfile build arg) against the current `fleet-ci` library after the mid-release library update superseded tag `v0.14.5`.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.14.4; saved sessions, connection controls and storage formats are unchanged.

## [0.14.5] - 2026-11-23

### Changed

- Trim MCP server instructions to remove redundant tool/parameter re-listings, the raw error-table dump, and unprefixed cross-service references.
- Migrate CI checks and image promotion to native Jenkins `fleetPipeline` with `mainCandidate`.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.14.4; saved sessions, connection controls and storage formats are unchanged.

## [0.14.4] - 2026-11-15

### Fixed

- Use the compact mobile sign-in viewer with native keyboard input, Paste and Zoom (2a291ea)
- Preserve editor focus while allowing touch controls to activate on WebKit (2a291ea)

### Upgrade

- Action required: none.
- Rollback: compatible with 0.14.3; saved sessions, connection controls and storage formats are unchanged.

## [0.14.3] - 2026-11-14

### Fixed

- Require signin-window 0.8.2 for package installations, so an existing 0.8.1 installation cannot miss the mobile remote-input fix.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.14.2; saved sessions, account controls and storage formats are unchanged.

## [0.14.2] - 2026-11-14

### Fixed

- Use signin-window 0.8.2 so phone users can open a keyboard in remote sign-in and edits remain bound to their original viewer.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.14.1; saved sessions, connection controls and account state are unchanged.

## [0.14.1] - 2026-11-12

_Publishes the changes since the last public release, which the public mirror did not receive; the package is unchanged from 0.14.0._

### Upgrade

- Action required: none.
- Rollback: compatible with 0.14.0.

[0.14.1]: https://github.com/benjamin-di/google-photos-mcp/releases/tag/v0.14.1

## [0.14.0] - 2026-11-12

### Added

- Identify the Photos build on owned pages and retained diagnostics, and forward it to the shared sign-in and connection pages using signin-window 0.8 (#3)

### Fixed

- Keep a disconnected Photos account closed until a new sign-in publishes (#4)
- Retain fixed startup guidance and preserve the native process role alongside product identity (#3)
- Preserve enclosing Rich console capture and recording while attributing diagnostics, and retain native sink-error handling and terminal rendering (#3)

### Upgrade

- Action required: give the further-account login service the existing Connections controls directory through `PHOTOS_CONNECTIONS_CONTROLS_DIR` (writable, the same directory as maintenance) with `CONNECTIONS_REQUIRE_CONTROLS=1`; without it the login service refuses to start (docs/CONNECTIONS.md).
- Rollback: compatible with 0.13.1; preserve current credentials, connection controls and owner bindings.

## [0.13.1] - 2026-11-03

### Fixed

- Use signin-window 0.7.1 for consistent mobile action widths, readable long labels and accessible checkbox touch targets.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.13.0; preserve current credentials, connection controls and owner bindings.

[0.13.1]: https://github.com/benjamin-di/google-photos-mcp/releases/tag/v0.13.1

## [0.13.0] - 2026-11-02

### Added

- Add optional `expected_connection` to `photos_list` album reads and `photos_album_remove`, with opaque `connection_epoch` tokens for supported managed accounts ([public changes](https://github.com/benjamin-di/google-photos-mcp/compare/v0.12.12...v0.13.0)).
- Add optional `expected_connection` to `photos_get` and `photos_download` so bound metadata reads and retained JPEG copies come from the captured connection, returning the same `connection_epoch` on success ([public changes](https://github.com/benjamin-di/google-photos-mcp/compare/v0.12.12...v0.13.0)).
- Report removal invocation `mutation.phase` and `mutation.definitely_unsent` so clients distinguish pre-send refusals from attempted writes and failed read-back ([public changes](https://github.com/benjamin-di/google-photos-mcp/compare/v0.12.12...v0.13.0)).

### Fixed

- Fence conditional album operations against replaced, pending or unaccepted credential publications, including replacements with equal snapshot generation numbers ([public changes](https://github.com/benjamin-di/google-photos-mcp/compare/v0.12.12...v0.13.0)).
- Reject malformed conditional album pages before returning binding or coverage evidence, and forbid automatic removal retries after an attempted write ([public changes](https://github.com/benjamin-di/google-photos-mcp/compare/v0.12.12...v0.13.0)).
- Reject missing, mismatched or conflicting provider media IDs in conditional `photos_get`, `photos_download` and album `details=true` responses before mixing metadata, enriching or issuing a usable link ([public changes](https://github.com/benjamin-di/google-photos-mcp/compare/v0.12.12...v0.13.0)).
- Bypass the shared thumbnail cache for conditional image reads so a replaced connection cannot serve or populate cached bytes ([public changes](https://github.com/benjamin-di/google-photos-mcp/compare/v0.12.12...v0.13.0)).

### Upgrade

- Action required: existing unbound clients need no changes; keep conditional automation disabled until all snapshot publishers and readers implement [verified publication custody](docs/conditional-album-cleanup.md), a normal publication establishes an accepted receipt, and the consumer retains its original binding. Never obtain a new token to repair an old capture.
- Rollback: compatible with 0.12.12 while conditional automation is disabled; disable it before reverting any publisher or reader, preserve controls, holds and retained work, and never replay uncertain removals.

## [0.12.12] - 2026-10-31

_No runtime changes from 0.12.11; add maintained release notes for publication. Earlier releases were not recorded here; see their tags._

### Upgrade

- Action required: none.
- Rollback: compatible with 0.12.11.

## [0.12.11] - 2026-10-31

### Changed

- Explain connection state, next steps and disconnect effects in plain language; retain browser-profile promises only where profiles are actually kept ([public changes](https://github.com/benjamin-di/google-photos-mcp/compare/v0.12.8...v0.12.12)).

### Fixed

- Preserve unsent form choices and keyboard focus during status updates, and keep sign-in recovery on the configured login route ([public changes](https://github.com/benjamin-di/google-photos-mcp/compare/v0.12.8...v0.12.12)).
- Document application-owned private deployment roots and the required records before HTTP startup, while preserving existing records during upgrades ([public changes](https://github.com/benjamin-di/google-photos-mcp/compare/v0.12.8...v0.12.12)).

### Upgrade

- Action required: follow [deployment provisioning and handoff](docs/DEPLOYMENT.md) before first HTTP startup or replacement; keep existing account data, controls, holds and work tickets intact.
- Rollback: retain deployment-protocol-aware readers and writers; never use an older reader that ignores holds or restore records independently of current sessions and revocations.

[0.12.12]: https://github.com/benjamin-di/google-photos-mcp/releases/tag/v0.12.12
[0.12.11]: https://github.com/benjamin-di/google-photos-mcp/compare/v0.12.8...v0.12.12