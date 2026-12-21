# Changelog

All notable changes are recorded here. This project follows
Semantic Versioning.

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