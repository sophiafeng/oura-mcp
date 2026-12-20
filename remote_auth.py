# remote_auth.py — single-user OAuth for the remote Oura MCP server.
# The MCP SDK handles the OAuth endpoints (metadata, /register, /authorize, /token, /revoke,
# PKCE). This file supplies storage and a password page: whoever knows MCP_PASSWORD is "you".
import os, json, time, hmac, html, hashlib, secrets, asyncio
from pathlib import Path
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, PlainTextResponse
from mcp.server.auth.provider import (
    AuthorizationParams, AuthorizationCode, RefreshToken, AccessToken,
    RegistrationError, TokenError, construct_redirect_uri)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

ACCESS_TTL = 60 * 60            # 1 hour
REFRESH_TTL = 90 * 24 * 3600    # 90 days
CODE_TTL = 5 * 60
PENDING_TTL = 10 * 60
MAX_CLIENTS = 20
LOCK_AFTER, LOCK_SECONDS = 5, 15 * 60   # per client IP
MAX_TRACKED_IPS = 10_000
FAIL_DELAY = 1.0   # seconds to wait after a wrong password (slows guessing)
# Where a sign-in may send its authorization code. Claude's connector callback by default.
DEFAULT_REDIRECTS = "https://claude.ai/api/mcp/auth_callback,https://claude.com/api/mcp/auth_callback"
SECURITY_HEADERS = {"X-Frame-Options": "DENY", "Content-Security-Policy": "frame-ancestors 'none'",
                    "Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}

def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class SingleUserProvider:
    def __init__(self, public_url: str, password: str, state_file: Path, allowed_redirects: list[str]):
        self.public_url, self.password = public_url, password
        self.state_file, self.allowed_redirects = state_file, allowed_redirects
        self.state = (json.loads(state_file.read_text()) if state_file.exists()
                      else {"clients": {}, "access": {}, "refresh": {}})
        self.codes: dict[str, AuthorizationCode] = {}
        self.pending: dict[str, tuple[str, AuthorizationParams, float]] = {}
        self.attempts: dict[str, list[float]] = {}  # ip -> [failures, locked_until, last_seen]

    # ---- persistence (tokens are stored only as SHA-256 hashes) ----
    def _save(self):
        now = time.time()
        for kind in ("access", "refresh"):
            self.state[kind] = {k: v for k, v in self.state[kind].items() if v["expires_at"] > now}
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state)); tmp.chmod(0o600); tmp.replace(self.state_file)

    def _issue(self, client_id: str, scopes: list[str], resource: str | None) -> OAuthToken:
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        now = int(time.time())
        common = {"client_id": client_id, "scopes": scopes, "resource": resource}
        self.state["access"][_h(access)] = {**common, "expires_at": now + ACCESS_TTL, "pair": _h(refresh)}
        self.state["refresh"][_h(refresh)] = {**common, "expires_at": now + REFRESH_TTL, "pair": _h(access)}
        self._save()
        return OAuthToken(access_token=access, expires_in=ACCESS_TTL, refresh_token=refresh,
                          scope=" ".join(scopes) or None)

    def _drop_pair(self, kind: str, key: str):
        rec = self.state[kind].pop(key, None)
        if rec:
            self.state["refresh" if kind == "access" else "access"].pop(rec["pair"], None)

    # ---- clients (dynamic registration, limited to allowed redirect URIs) ----
    async def get_client(self, client_id: str):
        c = self.state["clients"].get(client_id)
        return OAuthClientInformationFull.model_validate(c) if c else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        bad = [str(u) for u in client_info.redirect_uris or [] if str(u) not in self.allowed_redirects]
        if bad or not client_info.redirect_uris:
            raise RegistrationError("invalid_redirect_uri", f"Redirect URI not allowed: {', '.join(bad)}")
        clients = self.state["clients"]
        while len(clients) >= MAX_CLIENTS:
            clients.pop(next(iter(clients)))
        clients[client_info.client_id] = client_info.model_dump(mode="json")
        self._save()

    # ---- authorization: send the browser to our password page ----
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        now = time.time()
        self.pending = {k: v for k, v in self.pending.items() if v[2] > now}
        req = secrets.token_urlsafe(24)
        self.pending[req] = (client.client_id, params, now + PENDING_TTL)
        return f"{self.public_url}/login?req={req}"

    async def load_authorization_code(self, client, authorization_code: str):
        c = self.codes.get(authorization_code)
        return c if c and c.client_id == client.client_id else None

    async def exchange_authorization_code(self, client, authorization_code: AuthorizationCode) -> OAuthToken:
        if self.codes.pop(authorization_code.code, None) is None:
            raise TokenError("invalid_grant", "Authorization code already used")
        return self._issue(client.client_id, authorization_code.scopes, authorization_code.resource)

    # ---- tokens ----
    async def load_refresh_token(self, client, refresh_token: str):
        rec = self.state["refresh"].get(_h(refresh_token))
        if not rec or rec["client_id"] != client.client_id or rec["expires_at"] < time.time():
            return None
        return RefreshToken(token=refresh_token, client_id=rec["client_id"], scopes=rec["scopes"],
                            expires_at=rec["expires_at"], resource=rec["resource"], subject="owner")

    async def exchange_refresh_token(self, client, refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        if scopes and not set(scopes) <= set(refresh_token.scopes):
            raise TokenError("invalid_scope", "Cannot widen scopes on refresh")
        self._drop_pair("refresh", _h(refresh_token.token))  # rotate
        return self._issue(client.client_id, scopes or refresh_token.scopes, refresh_token.resource)

    async def load_access_token(self, token: str):
        rec = self.state["access"].get(_h(token))
        if not rec or rec["expires_at"] < time.time():
            return None
        return AccessToken(token=token, client_id=rec["client_id"], scopes=rec["scopes"],
                           expires_at=rec["expires_at"], resource=rec["resource"], subject="owner")

    async def revoke_token(self, token) -> None:
        key = _h(token.token)
        self._drop_pair("access" if key in self.state["access"] else "refresh", key)
        self._save()

    # ---- HTML login page + health check ----
    def install_routes(self, mcp):
        @mcp.custom_route("/healthz", methods=["GET"], include_in_schema=False)
        async def healthz(_: Request):
            return PlainTextResponse("ok")

        @mcp.custom_route("/login", methods=["GET", "POST"], include_in_schema=False)
        async def login(request: Request):
            if request.method == "GET":
                req = request.query_params.get("req", "")
                return self._page(req) if req in self.pending else self._expired()
            form = await request.form()
            req, pw = str(form.get("req", "")), str(form.get("password", ""))
            if req not in self.pending or self.pending[req][2] < time.time():
                return self._expired()
            ip, now = self._client_ip(request), time.time()
            rec = self.attempts.get(ip)
            if rec and now < rec[1]:
                return self._page(req, "Too many wrong attempts. Try again in a few minutes.", 429)
            if not hmac.compare_digest(pw.encode(), self.password.encode()):
                self._record_failure(ip, now)
                await asyncio.sleep(FAIL_DELAY)
                return self._page(req, "Wrong password.", 401)
            self.attempts.pop(ip, None)
            client_id, params, _ = self.pending.pop(req)
            code = secrets.token_urlsafe(32)
            self.codes[code] = AuthorizationCode(
                code=code, scopes=params.scopes or [], expires_at=time.time() + CODE_TTL,
                client_id=client_id, code_challenge=params.code_challenge,
                redirect_uri=params.redirect_uri,
                redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                resource=params.resource, subject="owner")
            return RedirectResponse(construct_redirect_uri(str(params.redirect_uri), code=code,
                                                           state=params.state), status_code=302)

    @staticmethod
    def _client_ip(request: Request) -> str:
        # On Fly, the edge proxy sets Fly-Client-IP and overwrites any client-supplied value.
        # Elsewhere that header could be forged, so fall back to the socket address.
        if os.environ.get("FLY_APP_NAME") and request.headers.get("fly-client-ip"):
            return request.headers["fly-client-ip"]
        return request.client.host if request.client else "unknown"

    def _record_failure(self, ip: str, now: float):
        if len(self.attempts) >= MAX_TRACKED_IPS:  # forget IPs not seen within the lock window
            self.attempts = {k: v for k, v in self.attempts.items() if v[2] > now - LOCK_SECONDS}
        rec = self.attempts.setdefault(ip, [0, 0.0, now])
        rec[0] += 1; rec[2] = now
        if rec[0] % LOCK_AFTER == 0:
            rec[1] = now + LOCK_SECONDS

    def _page(self, req: str, error: str = "", status: int = 200):
        _, params, _ = self.pending[req]
        dest = html.escape(str(params.redirect_uri).split("/")[2])
        err = f'<p style="color:#b00">{html.escape(error)}</p>' if error else ""
        body = f"""<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
<title>Oura MCP sign-in</title>
<body style="font-family:system-ui;max-width:24rem;margin:4rem auto;padding:0 1rem">
<h2>Oura MCP</h2><p>Sign in to let <b>{dest}</b> read your Oura data.</p>{err}
<form method=post><input type=hidden name=req value="{html.escape(req)}">
<input type=password name=password autofocus autocomplete=current-password placeholder=Password
 style="width:100%;padding:.6rem;font-size:1rem;box-sizing:border-box">
<button style="margin-top:.8rem;padding:.6rem 1.2rem;font-size:1rem">Allow</button></form>"""
        return HTMLResponse(body, status_code=status, headers=SECURITY_HEADERS)

    def _expired(self):
        return HTMLResponse("<p>This sign-in link expired. Start again from Claude.</p>",
                            status_code=400, headers=SECURITY_HEADERS)


def build_auth(public_url: str):
    password = os.environ.get("MCP_PASSWORD", "")
    if len(password) < 12:
        raise SystemExit("MCP_PASSWORD must be set and at least 12 characters")
    redirects = [u.strip() for u in os.environ.get("ALLOWED_REDIRECT_URIS", DEFAULT_REDIRECTS).split(",") if u.strip()]
    state_file = Path(os.environ.get("AUTH_STATE_FILE", "/data/auth_state.json"))
    provider = SingleUserProvider(public_url, password, state_file, redirects)
    settings = AuthSettings(
        issuer_url=public_url, resource_server_url=f"{public_url}/mcp",
        client_registration_options=ClientRegistrationOptions(enabled=True),
        revocation_options=RevocationOptions(enabled=True),
        validate_token_resource=False)
    return provider, settings
