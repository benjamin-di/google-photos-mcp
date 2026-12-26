# Connect a local MCP client

## Try the demo

With `uvx` on your PATH, choose one command. No Google setup is needed.

**Claude Code** (local to this project)

```sh
claude mcp add photos-demo --transport stdio --scope local -- uvx google-photos-mcp --demo
```

**Codex** (personal configuration)

```sh
codex mcp add photos-demo -- uvx google-photos-mcp --demo
```

Restart the client and ask it to search the demo for `sunset`, compare a contact
sheet and show three picks. The server speaks MCP over stdio. Running the server
alone in a terminal will wait for a client. When finished, remove the entry with
`claude mcp remove photos-demo --scope local` or `codex mcp remove photos-demo`.

## Connect your library

Complete [installation and sign-in](../README.md#quick-start) first. The server
runs on the machine where your client launches commands. Use absolute paths on
that machine, including the path from `command -v google-photos-mcp`. Keep the
configuration in your personal settings, outside shared projects.

## Claude Code

On Linux, run this from the directory where you want the server available.
The default local scope keeps the entry private to you in this project.
Replace the example email first.

```sh
claude mcp add photos --transport stdio --scope local \
  --env GOOGLE_PHOTOS_EXPECTED_EMAIL=you@example.com \
  --env PHOTOS_SESSION_DIR="$HOME/.photos-mcp/session" \
  --env PHOTOS_STATE_DIR="$HOME/.photos-mcp/state" \
  --env PHOTOS_DAILY_WRITE_BUDGET=0 \
  -- "$(command -v google-photos-mcp)" --transport stdio --read-only
```

Open `/mcp` in Claude Code to check the connection.

## Codex

Merge this into your personal `~/.codex/config.toml`. Replace all three paths
and the email, then run `codex mcp get google_photos` to check the entry.

```toml
[mcp_servers.google_photos]
command = "/home/you/.local/bin/google-photos-mcp"
args = ["--transport", "stdio", "--read-only"]

[mcp_servers.google_photos.env]
GOOGLE_PHOTOS_EXPECTED_EMAIL = "you@example.com"
PHOTOS_SESSION_DIR = "/home/you/.photos-mcp/session"
PHOTOS_STATE_DIR = "/home/you/.photos-mcp/state"
PHOTOS_DAILY_WRITE_BUDGET = "0"
```

## Claude Desktop and Cursor

Use the [quick start JSON](../README.md#3-connect-your-assistant).
In Claude Desktop, open **Settings → Developer → Edit Config**. In Cursor,
use your personal `~/.cursor/mcp.json`. If you already have an `mcpServers`
object, add just its `photos` entry. Restart the application.

These are configuration formats. The server is developed and tested on Linux.
A desktop app on another machine cannot start it using a local Linux path.

## VS Code

For Copilot, merge the [quick start JSON](../README.md#3-connect-your-assistant)
into your personal `~/.copilot/mcp-config.json` (or `$COPILOT_HOME/mcp-config.json`
if set). Keep `mcpServers` and add `"type": "stdio"` alongside `"command"` inside
`photos`. Use **MCP: List Servers** to check the connection.

If you already use the older VS Code profile `mcp.json`, its top-level key is
`servers` instead of `mcpServers`. Configure the server in just one location.

## What to expect

1. Ask for `photos_status` and check that `budgets.write_daily` is zero.
   If the command is missing, check the absolute path and restart your client.
2. Ask for a search and a contact sheet. Visual inspection needs a model
   and client that accept image results.
3. Ask to show the picks. [MCP Apps](https://modelcontextprotocol.io) clients
   that render `photos_show` display interactive cards. Other clients can still
   use the returned dates, notes and links. Client versions and policies vary.

With `--read-only`, `photos_status` reports `changes: []` and your client has no
upload, album change, trash or restore tools. A zero budget by itself keeps
those tools visible. Review your client’s data policy before connecting.

## Registry installs and remote clients

A Registry installer may launch the package with `uvx`. You still need to
set up your own session using the quick start and supply the matching email
and two private absolute directories. Check the write budget before use.

Clients that only accept remote URLs need a [hosted HTTP server](DEPLOYMENT.md#first-time-http-setup)
and compatible authentication. Hosting requires additional setup. Read the
[permission boundaries](CONNECTIONS.md) before exposing a service. One-time
download and upload links need a public URL. Video frame extraction has
[separate requirements](REFERENCE.md#video).
