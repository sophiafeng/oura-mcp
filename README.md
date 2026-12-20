# Oura MCP server

[![tests](https://github.com/sophiafeng/oura-mcp/actions/workflows/tests.yml/badge.svg)](https://github.com/sophiafeng/oura-mcp/actions/workflows/tests.yml)

> **Unofficial.** This is an independent hobby project. It is not affiliated with, endorsed by
> or supported by Oura. "Oura" is a trademark of Oura Health Oy.

Ask Claude about your Oura Ring data: *"How did I sleep this week?"*, *"Did my workouts affect my
readiness?"*, *"What was my resting heart rate last night?"*

This is a small, personal [MCP](https://modelcontextprotocol.io) server in Python. It is built for
**one person and their own ring**: you register your own Oura app, run your own copy, and your data
goes only between Oura, your server and Claude. It's a learning-friendly example of the pattern,
not a multi-user product.

It runs two ways from the same code:

- **Local:** Claude Desktop starts it on your Mac. No hosting, no extra sign-in.
- **Remote:** hosted on [Fly.io](https://fly.io) and added to Claude as a custom connector, so it
  works on the web and in the mobile app too. You connect by signing in with Oura, and only your
  own Oura account (by user ID) is let in.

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
| `get_temperature` | Nightly body temperature deviation and trend vs your baseline (°C) | `daily` |
| `get_tags` | Tags you log in the Oura app, with times and comments | `tag` |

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
  file adds "sign in with Oura" limited to one allowed Oura user ID, and hashed token storage.
  Sign-in codes can only go to Claude's own callback address.
- **`oura_auth.py`**: a one-time Oura sign-in for local mode. It saves your tokens to
  `~/.oura_tokens.json` and prints your Oura user ID.
- **`with-oura-creds.sh`**: reads your Oura app credentials from the macOS Keychain and passes
  them to a command, so they never sit in a file or config.

## Setup

You need Python 3.10+ and an Oura Ring with an account.

### 1. Register an Oura app

At [developer.ouraring.com](https://developer.ouraring.com), create an application:

- Redirect URIs: `http://localhost:8080/callback`, plus `https://<app-name>.fly.dev/oura/callback`
  if you will host it remotely
- Scopes: `personal`, `daily`, `heartrate`, `workout`, `stress`, `spo2` and `tag` (`personal` lets the
  server read your user ID; each tool's scope is listed above)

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

Your browser opens Oura's consent page and asks for `personal daily heartrate workout stress spo2 tag`.
To ask for a different set, use the names your Oura app lists:
`OURA_SCOPES="daily heartrate workout" ./with-oura-creds.sh .venv/bin/python oura_auth.py`.
It prints your Oura user ID; note it if you will host the server remotely.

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
| `ALLOWED_OURA_USER_ID` | Your Oura user ID (printed by `oura_auth.py`; the "not allowed" page also shows the ID of whoever signed in) |

Optional: `OURA_SCOPES` (default `personal daily heartrate workout stress spo2 tag`) and
`ALLOWED_REDIRECT_URIS` (default: Claude's connector callbacks). Then deploy:

```bash
fly deploy --ha=false
```

`--ha=false` keeps it to one machine, since a second machine would hold its own copy of the
single-use tokens. The machine sleeps when idle and wakes on the next request.

Finally, in Claude go to **Settings → Connectors → Add custom connector** and enter
`https://<app-name>.fly.dev/mcp`. Claude sends you to Oura's sign-in page. After you allow
access, the server checks your Oura user ID, saves the Oura tokens from that sign-in to its disk,
and lets Claude in. To re-link Oura later (for example to add a scope), just reconnect the
connector; there is no token copying step.

How the remote sign-in works:

1. Claude registers itself (only Claude's callback addresses are accepted) and opens `/authorize`.
2. The server sends the browser to `/oura/start`, which sets a short-lived cookie tying the
   sign-in to that browser, then on to Oura's consent page.
3. Oura redirects to `/oura/callback`. The server checks the state and the cookie, trades the code
   for Oura tokens, reads `personal_info`, and compares the user ID with `ALLOWED_OURA_USER_ID`.
4. On a match, Claude gets a one-time code; MCP tokens are stored only as hashes and rotate on
   refresh. Any other Oura account gets an error page, and nothing is saved.

> Once the remote server holds your tokens, remove the local entry from Claude Desktop. The
> connector works there too, and two copies refreshing the same tokens will break each other.

## Development

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest
```

The tests run offline against a fake Oura API, so they need no credentials. They cover the
Oura sign-in and user ID allowlist, token rotation, refresh safety, pagination, error messages
and every tool's output. GitHub Actions runs them on every push and pull request.

## Limitations

- **Single user.** One set of Oura tokens and one allowed Oura account. There are no accounts.
- **Uses `mcp` 2.x** (`MCPServer`).
- **macOS-centric local setup** (the Keychain wrapper). On other systems, export
  `OURA_CLIENT_ID` and `OURA_CLIENT_SECRET` yourself.

## Security

See [SECURITY.md](SECURITY.md) to report a problem privately.

## License

[MIT](LICENSE)
