# Security

This is a personal, single-user project that handles health data, so security reports are welcome.

## Reporting a vulnerability

Please **don't open a public issue**. Use GitHub's private reporting instead:
**Security tab → Report a vulnerability** on this repository. I'll reply as soon as I can.

Include what you found, how to reproduce it, and what an attacker could do with it.

## What's in scope

- `remote_auth.py`: the sign-in in front of the remote server (OAuth, sign in with Oura, user ID allowlist, token storage)
- `oura_server.py`: how Oura tokens are stored, refreshed and used
- Anything that could expose someone's Oura data or credentials

Out of scope: Oura's own API, the MCP SDK, Fly.io, and denial-of-service by flooding requests.

## How secrets are handled

- No secret is ever committed. Oura client credentials live in the macOS Keychain (local) or the
  host's secret store (remote). There is no connector password: you connect by signing in with
  Oura, and only the Oura user ID in `ALLOWED_OURA_USER_ID` is let in.
- Oura tokens live in a file readable only by the server's user (`0600`), outside the repo.
- MCP access and refresh tokens are stored only as SHA-256 hashes; refresh tokens rotate on use.
- Sign-in codes are only ever sent to Claude's OAuth callback. The round trip through Oura is
  protected by a single-use state value tied to the browser with a cookie, and the sign-in pages
  refuse to be framed.

If you deploy your own copy, set `ALLOWED_OURA_USER_ID` to your own Oura user ID and keep your
host's secrets private.
