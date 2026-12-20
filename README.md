# Oura MCP server

A small [MCP](https://modelcontextprotocol.io) server that lets Claude read your Oura Ring data.
It offers three tools: `get_steps`, `get_sleep` and `get_readiness` (each takes a `start_date`
and `end_date` in `YYYY-MM-DD`).

It runs in two modes from the same code:

- **Local (stdio):** Claude Desktop starts it as a child process on your Mac.
- **Remote (HTTPS + OAuth):** hosted on Fly.io and added to Claude as a custom connector, so it
  works on web, desktop and mobile. A password page guards it; only Claude's OAuth callback may
  receive sign-in codes.

## Files

| File | Purpose |
|---|---|
| `oura_server.py` | The MCP server and its tools. Remote mode turns on when `PUBLIC_URL` is set. |
| `remote_auth.py` | Single-user OAuth provider for remote mode: password page, token storage (hashed), lockout. |
| `oura_auth.py` | One-time Oura OAuth sign-in; saves tokens to `~/.oura_tokens.json`. |
| `with-oura-creds.sh` | Reads the Oura client ID/secret from the macOS Keychain and runs a command with them. |
| `smoke_test.py` | Starts the local server like Claude Desktop would and calls `get_sleep` (uses real Oura data). |
| `tests/` | Automated offline tests, run in CI by `.github/workflows/tests.yml`. |
| `Dockerfile`, `fly.example.toml` | Deployment to Fly.io. Copy `fly.example.toml` to `fly.toml` and set your app name. |

## Setup

1. Register an app at developer.ouraring.com with redirect URI `http://localhost:8080/callback`.
2. Python 3.10+:
   ```bash
   python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
   ```
3. Store credentials in the Keychain (each command prompts; nothing is echoed):
   ```bash
   security add-generic-password -U -s oura-mcp -a client_id -w
   security add-generic-password -U -s oura-mcp -a client_secret -w
   ```
4. Sign in to Oura: `./with-oura-creds.sh .venv/bin/python oura_auth.py`
5. Check it works: `.venv/bin/python smoke_test.py`

### Tests

Offline tests (Oura's API is faked) cover sign-in, lockout, token rotation and Oura token refresh.
They run on every push via GitHub Actions.

```bash
.venv/bin/pip install -r requirements-dev.txt && .venv/bin/pytest
```

### Remote (Fly.io)

```bash
cp fly.example.toml fly.toml   # set app name and PUBLIC_URL
fly apps create <app-name> && fly volumes create oura_data -r sjc -s 1 -y
# Set secrets: OURA_CLIENT_ID, OURA_CLIENT_SECRET, MCP_PASSWORD (12+ chars), and once,
# OURA_TOKENS_SEED (contents of ~/.oura_tokens.json) to seed the volume. Then:
fly deploy --ha=false
fly secrets unset OURA_TOKENS_SEED
```

Then in Claude: **Settings → Connectors → Add custom connector**, URL `https://<app-name>.fly.dev/mcp`.

Run only one copy (local *or* remote) against a given Oura sign-in: Oura refresh tokens are
single-use, so two copies would invalidate each other.

## Notes

- `mcp` is pinned below 2.0; 2.x renamed `FastMCP` to `MCPServer`.
