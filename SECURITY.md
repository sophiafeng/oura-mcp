# Security

This is a personal, single-user project that handles health data, so security reports are welcome.

## Reporting a vulnerability

Please **don't open a public issue**. Use GitHub's private reporting instead:
**Security tab → Report a vulnerability** on this repository. I'll reply as soon as I can.

Include what you found, how to reproduce it, and what an attacker could do with it.

## What's in scope

- `remote_auth.py`: the sign-in in front of the remote server (OAuth, login page, token storage, lockout)
- `oura_server.py`: how Oura tokens are stored, refreshed and used
- Anything that could expose someone's Oura data or credentials

Out of scope: Oura's own API, the MCP SDK, Fly.io, and denial-of-service by flooding requests.

## How secrets are handled

- No secret is ever committed. Oura client credentials and the connector password live in the
  macOS Keychain (local) or the host's secret store (remote).
- Oura tokens live in a file readable only by the server's user (`0600`), outside the repo.
- MCP access and refresh tokens are stored only as SHA-256 hashes; refresh tokens rotate on use.
- Sign-in codes are only ever sent to Claude's OAuth callback; wrong passwords lock out the
  offending IP address for 15 minutes after 5 tries.

If you deploy your own copy, use a long random connector password and keep your host's secrets private.
