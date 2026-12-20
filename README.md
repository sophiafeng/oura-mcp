# Oura MCP server

[![tests](https://github.com/sophiafeng/oura-mcp/actions/workflows/tests.yml/badge.svg)](https://github.com/sophiafeng/oura-mcp/actions/workflows/tests.yml)

Ask Claude about your Oura Ring data: *"How did I sleep this week?"*, *"Did my workouts affect my
readiness?"*, *"What was my resting heart rate last night?"*

This is a small, personal [MCP](https://modelcontextprotocol.io) server in Python. It is built for
**one person and their own ring**: you register your own Oura app, run your own copy, and your data
goes only between Oura, your server and Claude. It's a learning-friendly example of the pattern,
not a multi-user product.

It runs two ways from the same code:

- **Local:** Claude Desktop starts it on your Mac. No hosting, no extra sign-in.
- **Remote:** hosted on [Fly.io](https://fly.io) and added to Claude as a custom connector, so it
  works on the web and in the mobile app too. A sign-in page protects it.

## Tools

| Tool | What it returns | Oura scope |
|---|---|---|
| `get_sleep` | Daily sleep score | `daily` |
| `get_sleep_details` | Each sleep: total/deep/REM/light minutes, efficiency, heart rate, HRV, bedtimes | `daily` |
| `get_readiness` | Daily readiness score | `daily` |
| `get_steps` | Daily steps and activity score | `daily` |
| `get_workouts` | Activity, intensity, calories, distance, start and end | `workout` |
| `get_heart_rate` | Per day: min, average, max and lowest resting bpm | `heartrate` |
| `get_stress` | Minutes of high stress and high recovery, day summary | `stress` |
| `get_spo2` | Nightly average blood oxygen, breathing disturbance index | `spo2` |

Every tool takes `start_date` and `end_date` as `YYYY-MM-DD`. If Oura refuses (expired sign-in,
missing scope, rate limit, outage), Claude gets a plain-language explanation instead of a stack trace.

## How it works

```
Claude ──HTTPS /mcp──▶ remote_auth.py ──▶ oura_server.py ──▶ Oura API v2
        (sign-in)       checks token       tools, token
                                           refresh
```

- **`oura_server.py`**: the MCP server and its tools. It reads your Oura tokens from a file and
  refreshes them when they expire. Oura refresh tokens work **once**, so refreshes are serialized.
  Only one copy of the server should ever hold a given set of tokens.
- **`remote_auth.py`**: remote mode only. The MCP SDK provides the standard OAuth endpoints; this
  file adds a password page, hashed token storage and a per-IP lockout. Sign-in codes can only go
  to Claude's own callback address.
- **`oura_auth.py`**: a one-time Oura sign-in that saves your tokens to `~/.oura_tokens.json`.
- **`with-oura-creds.sh`**: reads your Oura app credentials from the macOS Keychain and passes
  them to a command, so they never sit in a file or config.

## Setup

You need Python 3.10+ and an Oura Ring with an account.

### 1. Register an Oura app

At [developer.ouraring.com](https://developer.ouraring.com), create an application:

- Redirect URI: `http://localhost:8080/callback`
- Scopes: at least `daily`, `heartrate` and `workout`; add `stress` and `spo2` for those tools

(Oura retired personal access tokens in December 2025, so an OAuth app is required.)

### 2. Install

```bash
git clone https://github.com/sophiafeng/oura-mcp && cd oura-mcp
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

### 3. Store your Oura app credentials in the Keychain

Each command prompts for the value, and nothing is echoed to the screen:

```bash
security add-generic-password -U -s oura-mcp -a client_id -w
security add-generic-password -U -s oura-mcp -a client_secret -w
```

### 4. Sign in to Oura

```bash
./with-oura-creds.sh .venv/bin/python oura_auth.py
```

Your browser opens Oura's consent page. To request more scopes, set them first, using the
names your Oura app lists:
`OURA_SCOPES="daily heartrate workout stress spo2" ./with-oura-creds.sh .venv/bin/python oura_auth.py`.

### 5. Check it works

```bash
.venv/bin/python smoke_test.py
```

## Use it locally with Claude Desktop

Add this to `~/Library/Application Support/Claude/claude_desktop_config.json` under
`mcpServers` (use absolute paths), then restart Claude Desktop:

```json
"oura": {
  "command": "/path/to/oura-mcp/with-oura-creds.sh",
  "args": ["/path/to/oura-mcp/.venv/bin/python", "/path/to/oura-mcp/oura_server.py"]
}
```

## Host it for Claude on web and mobile (Fly.io)

```bash
cp fly.example.toml fly.toml          # set your app name and PUBLIC_URL
fly apps create <app-name>
fly volumes create oura_data -a <app-name> -r sjc -s 1 -y
```

Set these as Fly secrets (`fly secrets set NAME=value`, or `fly secrets import` from stdin so
values stay out of your shell history):

| Secret | Value |
|---|---|
| `OURA_CLIENT_ID`, `OURA_CLIENT_SECRET` | Your Oura app credentials |
| `MCP_PASSWORD` | A long password for the connector's sign-in page (12+ characters) |
| `OURA_TOKENS_SEED` | The contents of `~/.oura_tokens.json`, once, to seed the server's disk |

Then deploy and remove the seed:

```bash
fly deploy --ha=false
fly secrets unset OURA_TOKENS_SEED
```

`--ha=false` keeps it to one machine, since a second machine would hold its own copy of the
single-use tokens. The machine sleeps when idle and wakes on the next request.

Finally, in Claude go to **Settings → Connectors → Add custom connector**, enter
`https://<app-name>.fly.dev/mcp`, and sign in with your `MCP_PASSWORD`.

> Once the remote server holds your tokens, remove the local entry from Claude Desktop. The
> connector works there too, and two copies refreshing the same tokens will break each other.

## Development

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest
```

The tests run offline against a fake Oura API, so they need no credentials. They cover the
sign-in flow, lockout, token rotation, refresh safety, pagination, error messages and every
tool's output. GitHub Actions runs them on every push and pull request.

## Limitations

- **Single user.** One set of Oura tokens and one connector password. There are no accounts.
- **Pinned to `mcp` 1.x.** Version 2 renamed `FastMCP` to `MCPServer`, and an upgrade is planned.
- **macOS-centric local setup** (the Keychain wrapper). On other systems, export
  `OURA_CLIENT_ID` and `OURA_CLIENT_SECRET` yourself.

## Security

See [SECURITY.md](SECURITY.md) to report a problem privately.

## License

[MIT](LICENSE)
