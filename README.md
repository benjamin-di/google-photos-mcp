# Google Photos MCP

<!-- mcp-name: io.github.benjamin-di/google-photos-mcp -->

**Search your existing Google Photos library from Claude, Codex or another MCP client.**
Find pictures without picking them by hand first. Ask your assistant to compare
the shots, explain its choices and show you a shortlist.

> Find my sunset photos. Pick three for a set of prints, one with sailboats,
> one with mountains and one with a lighthouse. Tell me why they work together.

![A contact sheet of nine sunsets and three gallery picks with notes about the sails, mountain ridges and lighthouse](https://raw.githubusercontent.com/benjamin-di/google-photos-mcp/main/docs/selection.jpg)

*Real demo output using synthetic images and example picks.*
[Watch the 12-second walkthrough](https://raw.githubusercontent.com/benjamin-di/google-photos-mcp/main/docs/demo.gif)
· [Try it](#try-the-demo) · [Connect your library](#quick-start) · [Privacy](#privacy) · [PyPI](https://pypi.org/project/google-photos-mcp/)

## Try the demo

**No Google account or browser needed.** Install [uv](https://docs.astral.sh/uv/)
and choose one command.

**Claude Code** · Only in the current project

```sh
claude mcp add photos-demo --transport stdio --scope local -- uvx google-photos-mcp --demo
```

**Codex** · Personal configuration

```sh
codex mcp add photos-demo -- uvx google-photos-mcp --demo
```

<details>
<summary>Other local clients using mcpServers</summary>

Merge this entry into your private client configuration.

```json
{
  "mcpServers": {
    "photos-demo": {
      "command": "uvx",
      "args": ["google-photos-mcp", "--demo"]
    }
  }
}
```

</details>

Restart your client, choose a vision-capable model and paste this prompt.

> Use photos-demo to search for sunset photos. Compare all nine on a contact
> sheet. Show me one with sailboats, one with mountains and one with a
> lighthouse. Add a short note to each pick.

**What to expect** · The demo returns a numbered JPEG of the picks and a list
with notes. Clients with MCP Apps can display the gallery above. Some clients
show only text. The walkthrough uses a scripted selection and the real tool
results. Your assistant may choose differently.

The demo searches only the nine bundled sunsets. It never opens your Google
session. Your client may send the illustrations and prompt to its model.
[Remove the demo or troubleshoot setup](https://github.com/benjamin-di/google-photos-mcp/blob/main/docs/CLIENTS.md#try-the-demo)
before connecting your library.

## How it works

Since [31 March 2025](https://developers.google.com/photos/support/updates), Google's
Library API limits access to media created by the calling app. The Picker API lets
you choose items yourself. This [MCP](https://modelcontextprotocol.io) server uses
the Google Photos web app's own search. Find people, places, dates or text in
images without selecting files by hand or building a separate index.

Google can return loose matches. A vision-capable assistant can check the images
before recommending any. Partner sharing and the Locked Folder are outside the
supported scope.

> **Unofficial and independent of Google.** The web interface can change or stop
> working. Automated access may conflict with Google's terms. Use only your own
> account, at your own risk. The browser profile and saved session carry **full
> Google account authority**. Returned images and metadata can reach your model
> provider. Read [Privacy](#privacy) before signing in.

## Quick start

This local setup uses Linux, Python 3.12+, [uv](https://docs.astral.sh/uv/),
a graphical desktop and an MCP client that can run a local command over stdio.
You'll need at least one photo in your library.

### 1. Install

```sh
uv tool install "google-photos-mcp[session]"
photos-mcp-session browser install
command -v google-photos-mcp
```

Save the path printed by the last command. If the commands aren't on your
`PATH`, run `uv tool update-shell` and open a new terminal.

### 2. Sign in on your computer

The dedicated browser profile is experimental. Replace `you@example.com` with
your Google account address. Sign in yourself in the window that opens. Wait for
it to close before running the export, which opens the library and one photo.

```sh
photos-mcp-session browser login --profile ~/.photos-mcp/profile
photos-mcp-session browser export --profile ~/.photos-mcp/profile \
  --out ~/.photos-mcp/session --expected-email you@example.com
```

If Chromium sign-in fails, see [browser options and session refresh](https://github.com/benjamin-di/google-photos-mcp/blob/main/docs/REFERENCE.md#installation-options).
Keep the profile and export private. Never paste their contents into chat.

### 3. Connect your assistant

For clients that use `mcpServers`, merge this entry into your private configuration.
Replace the executable path, home directory and email. See [Claude Code, Codex,
Claude Desktop, Cursor and VS Code setup](https://github.com/benjamin-di/google-photos-mcp/blob/main/docs/CLIENTS.md)
for the format your client expects.

```json
{
  "mcpServers": {
    "photos": {
      "command": "/home/you/.local/bin/google-photos-mcp",
      "args": ["--transport", "stdio", "--read-only"],
      "env": {
        "GOOGLE_PHOTOS_EXPECTED_EMAIL": "you@example.com",
        "PHOTOS_SESSION_DIR": "/home/you/.photos-mcp/session",
        "PHOTOS_STATE_DIR": "/home/you/.photos-mcp/state",
        "PHOTOS_DAILY_WRITE_BUDGET": "0"
      }
    }
  }
}
```

**Start read-only.** This command leaves out album changes, uploads, trash,
restore and transfer links. It also forces the write budget to zero. The session
still carries full account authority. Searches, local cache writes and sending
results to the model still work.

### 4. Try a search

Restart your client and ask it to run `photos_status`. Look for `session.state`
of `ok`, `changes` of `[]` and `budgets.write_daily` of `0`. This checks local state only.
Try a real search for something you know is in your library.

> Find up to four beach photos. Check the pictures and show me only ones with waves.

If you get `session_unavailable`, check the absolute paths. For `session_expired`,
repeat the export in step 2, signing in again if needed.
[More troubleshooting](https://github.com/benjamin-di/google-photos-mcp/blob/main/docs/REFERENCE.md#operations)

## More things to try

| Ask your assistant | What it does |
| --- | --- |
| “Show me this day over the past three years.” | Looks back by calendar date. |
| “Find a photo of the dishwasher label and read the model number.” | Searches for text and inspects the image. |
| “Which of my favourite photos would work as a wide banner?” | Compares framing across favourites. |
| “Find the part of this video where the boat leaves the harbour.” | Samples numbered stills, without audio. Requires [video support](https://github.com/benjamin-di/google-photos-mcp/blob/main/docs/REFERENCE.md#video). |
| “Create a private album called Summer Light with those three sunsets.” | Creates an album after you enable writes. |

To enable changes, remove `--read-only`, set a positive daily write budget
and restart the server. A zero budget alone still exposes upload tools that
can fetch a URL or stage a file.
Omitting the setting gives **500 units per account per day**. Require client
approval before removing items, deleting albums, moving photos to trash or
adding to shared albums. The server flags these tools as destructive.
**Your client controls whether it asks.** The server can restore trashed items
and cannot empty the trash, edit photos or change who shares an album.

## Privacy

- **On your computer** the server keeps session files, state and a thumbnail
  cache of up to 2 GiB. Set `PHOTOS_CACHE_MAX_BYTES` to `0` to disable the cache.
- **In chat** your MCP client and model provider can receive search results,
  metadata and images used for visual inspection. Gallery thumbnails travel
  separately as client metadata. Original files can include GPS coordinates.
- **To disconnect locally**, remove the server from your client and stop it.
  Revoke the browser session in your Google account security settings. Keep
  any remaining local files private. [Hosted disconnect and recovery](https://github.com/benjamin-di/google-photos-mcp/blob/main/docs/CONNECTIONS.md)

## Hosted sign-in

For a shared server, the account owner opens a [sign-in link](https://github.com/benjamin-di/google-photos-mcp/blob/main/docs/REFERENCE.md#signing-in-with-a-link)
and signs in to Google through [signin-window](https://github.com/benjamin-di/signin-window).
The browser profile stays on the login service so it can refresh the session.
See [self-hosting setup](https://github.com/benjamin-di/google-photos-mcp/blob/main/docs/DEPLOYMENT.md#first-time-http-setup).

## Documentation

| Guide | Contents |
| --- | --- |
| [Tools](https://github.com/benjamin-di/google-photos-mcp/blob/main/docs/REFERENCE.md#tools) | Search, contact sheets, photo cards, albums, uploads, downloads and errors |
| [Configuration](https://github.com/benjamin-di/google-photos-mcp/blob/main/docs/REFERENCE.md#configuration) | Budgets, cache, optional tools and environment variables |
| [Safety and Google posture](https://github.com/benjamin-di/google-photos-mcp/blob/main/docs/REFERENCE.md#safety-and-google-posture) | Allowed changes, shared albums, pacing and session handling |
| [Session snapshot](https://github.com/benjamin-di/google-photos-mcp/blob/main/docs/REFERENCE.md#session-snapshot) | File formats, expiry and refresh |
| [Self-hosting](https://github.com/benjamin-di/google-photos-mcp/blob/main/docs/DEPLOYMENT.md#first-time-http-setup) | Required state setup before starting HTTP or Docker |
| [Accounts](https://github.com/benjamin-di/google-photos-mcp/blob/main/docs/REFERENCE.md#accounts) | Multiple users, sign-in links, proxy and Compose configuration |
| [Development](https://github.com/benjamin-di/google-photos-mcp/blob/main/docs/REFERENCE.md#development) | Tests, source layout and build identity |

[Contributing](https://github.com/benjamin-di/google-photos-mcp/blob/main/CONTRIBUTING.md) · [Report a security issue privately](https://github.com/benjamin-di/google-photos-mcp/blob/main/SECURITY.md)

## Licence and provenance

MIT (`LICENSE`). Based on [vsmelov/google-photos-mcp](https://github.com/vsmelov/google-photos-mcp),
used under the MIT licence with its author's permission;
vendors a modified subset of [gpwc](https://github.com/xob0t/google_photos_web_client) and
derives its parser fixtures from [Google-Photos-Toolkit](https://github.com/xob0t/Google-Photos-Toolkit),
both MIT. See `NOTICE` and `THIRD_PARTY_NOTICES`.
