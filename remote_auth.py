# remote_auth.py — single-user OAuth for the remote Oura MCP server.
# The MCP SDK handles the OAuth endpoints (metadata, /register, /authorize, /token, /revoke,
# PKCE). This file supplies storage and the sign-in: /authorize sends the browser to Oura,
# and only the Oura account whose user ID is ALLOWED_OURA_USER_ID gets an MCP token.
import os, json, time, hmac, html, hashlib, secrets
from collections.abc import Awaitable, Callable
from pathlib import Path
from urllib.parse import urlencode
import httpx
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
MAX_PENDING = 100
# Where a sign-in may send its authorization code. Claude's connector callback by default.
DEFAULT_REDIRECTS = "https://claude.ai/api/mcp/auth_callback,https://claude.com/api/mcp/auth_callback"
# "personal" lets us read the Oura user ID; the rest are what the tools read.
DEFAULT_OURA_SCOPES = "personal daily heartrate workout stress spo2 tag"
OURA_AUTHORIZE_URL = "https://cloud.ouraring.com/oauth/authorize"
OURA_TOKEN_URL = "https://api.ouraring.com/oauth/token"
OURA_PERSONAL_INFO_URL = "https://api.ouraring.com/v2/usercollection/personal_info"
STATE_COOKIE = "oura_signin"
SECURITY_HEADERS = {"X-Frame-Options": "DENY", "Content-Security-Policy": "frame-ancestors 'none'",
                    "Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}

def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class SingleUserProvider:
    def __init__(self, public_url: str, state_file: Path, allowed_redirects: list[str], *,
                 oura_client_id: str, oura_client_secret: str, allowed_user_id: str, oura_scopes: str,
                 store_oura_tokens: Callable[[dict], Awaitable[None]]):
        self.public_url, self.state_file, self.allowed_redirects = public_url, state_file, allowed_redirects
        self.oura_client_id, self.oura_client_secret = oura_client_id, oura_client_secret
        self.allowed_user_id, self.oura_scopes = allowed_user_id, oura_scopes
        self.store_oura_tokens = store_oura_tokens
        self.callback_url = f"{public_url}/oura/callback"  # register this in Oura's developer portal
        self._http_client = lambda: httpx.AsyncClient(timeout=15)
        self.state = (json.loads(state_file.read_text()) if state_file.exists()
                      else {"clients": {}, "access": {}, "refresh": {}})
        self.codes: dict[str, AuthorizationCode] = {}
        self.pending: dict[str, tuple[str, AuthorizationParams, float]] = {}  # Oura state -> request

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

    # ---- authorization: send the browser to Oura's sign-in page ----
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        now = time.time()
        self.pending = {k: v for k, v in self.pending.items() if v[2] > now}
        while len(self.pending) >= MAX_PENDING:
            self.pending.pop(next(iter(self.pending)))
        state = secrets.token_urlsafe(32)
        self.pending[state] = (client.client_id, params, now + PENDING_TTL)
        # Our own /oura/start ties this sign-in to the browser (cookie) before going to Oura.
        return f"{self.public_url}/oura/start?state={state}"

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

    # ---- the round trip through Oura + health check ----
    def install_routes(self, mcp):
        @mcp.custom_route("/healthz", methods=["GET"], include_in_schema=False)
        async def healthz(_: Request):
            return PlainTextResponse("ok")

        @mcp.custom_route("/oura/start", methods=["GET"], include_in_schema=False)
        async def oura_start(request: Request):
            state = request.query_params.get("state", "")
            if not self._pending_ok(state):
                return self._error_page("This sign-in link expired. Start again from Claude.", 400)
            url = OURA_AUTHORIZE_URL + "?" + urlencode({
                "response_type": "code", "client_id": self.oura_client_id,
                "redirect_uri": self.callback_url, "scope": self.oura_scopes, "state": state})
            resp = RedirectResponse(url, status_code=302, headers=SECURITY_HEADERS)
            resp.set_cookie(STATE_COOKIE, state, max_age=PENDING_TTL, path="/oura/",
                            secure=True, httponly=True, samesite="lax")
            return resp

        @mcp.custom_route("/oura/callback", methods=["GET"], include_in_schema=False)
        async def oura_callback(request: Request):
            return await self._callback(request)

    def _pending_ok(self, state: str) -> bool:
        return bool(state) and state in self.pending and self.pending[state][2] > time.time()

    async def _callback(self, request: Request):
        q = request.query_params
        state = q.get("state", "")
        cookie = request.cookies.get(STATE_COOKIE, "")
        # The state must be one we issued, unused, unexpired, and started in this same browser.
        if not self._pending_ok(state) or not hmac.compare_digest(state.encode(), cookie.encode()):
            return self._error_page("This sign-in link expired or was opened in another browser. "
                                    "Start again from Claude.", 400)
        client_id, params, _ = self.pending.pop(state)  # single use, whatever happens next
        if q.get("error") or not q.get("code"):
            return self._error_page("Oura sign-in was cancelled. Start again from Claude.", 400)
        try:
            async with self._http_client() as c:
                r = await c.post(OURA_TOKEN_URL, data={
                    "grant_type": "authorization_code", "code": q["code"],
                    "redirect_uri": self.callback_url,
                    "client_id": self.oura_client_id, "client_secret": self.oura_client_secret})
                if r.status_code != 200:
                    return self._error_page("Oura did not accept the sign-in. Start again from Claude.", 502)
                tokens = r.json()
                me = await c.get(OURA_PERSONAL_INFO_URL,
                                 headers={"Authorization": f"Bearer {tokens['access_token']}"})
        except (httpx.HTTPError, ValueError, KeyError):
            return self._error_page("Could not reach Oura. Try again in a minute.", 502)
        if me.status_code in (401, 403):
            return self._error_page("Oura did not share your account ID. When Oura asks, allow "
                                    "the \u201cpersonal\u201d permission, then start again from Claude.", 403)
        try:
            me.raise_for_status()
            user_id = str(me.json()["id"])
        except (httpx.HTTPError, ValueError, KeyError):
            return self._error_page("Could not read your Oura account. Try again in a minute.", 502)
        if not hmac.compare_digest(user_id.encode(), self.allowed_user_id.encode()):
            # Showing the ID is safe (it is the account that just signed in) and helps set it up.
            return self._error_page(f"This Oura account is not allowed to use this server. "
                                    f"(Its Oura user ID is {user_id}.)", 403)
        await self.store_oura_tokens(tokens)  # newest Oura tokens become the server's tokens
        code = secrets.token_urlsafe(32)
        self.codes[code] = AuthorizationCode(
            code=code, scopes=params.scopes or [], expires_at=time.time() + CODE_TTL,
            client_id=client_id, code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource, subject="owner")
        resp = RedirectResponse(construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state),
                                status_code=302, headers=SECURITY_HEADERS)
        resp.delete_cookie(STATE_COOKIE, path="/oura/", secure=True, httponly=True, samesite="lax")
        return resp

    @staticmethod
    def _error_page(message: str, status: int):
        body = f"""<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
<title>Oura MCP sign-in</title>
<body style="font-family:system-ui;max-width:28rem;margin:4rem auto;padding:0 1rem">
<h2>Oura MCP</h2><p>{html.escape(message)}</p>"""
        return HTMLResponse(body, status_code=status, headers=SECURITY_HEADERS)


def build_auth(public_url: str, store_oura_tokens: Callable[[dict], Awaitable[None]]):
    """Return (provider, AuthSettings). store_oura_tokens(tokens) saves the Oura tokens from each sign-in."""
    missing = [k for k in ("OURA_CLIENT_ID", "OURA_CLIENT_SECRET", "ALLOWED_OURA_USER_ID")
               if not os.environ.get(k, "").strip()]
    if missing:
        raise SystemExit(f"Remote mode needs these environment variables: {', '.join(missing)}")
    redirects = [u.strip() for u in os.environ.get("ALLOWED_REDIRECT_URIS", DEFAULT_REDIRECTS).split(",") if u.strip()]
    state_file = Path(os.environ.get("AUTH_STATE_FILE", "/data/auth_state.json"))
    provider = SingleUserProvider(
        public_url, state_file, redirects,
        oura_client_id=os.environ["OURA_CLIENT_ID"].strip(),
        oura_client_secret=os.environ["OURA_CLIENT_SECRET"].strip(),
        allowed_user_id=os.environ["ALLOWED_OURA_USER_ID"].strip(),
        oura_scopes=os.environ.get("OURA_SCOPES", DEFAULT_OURA_SCOPES),
        store_oura_tokens=store_oura_tokens)
    settings = AuthSettings(
        issuer_url=public_url, resource_server_url=f"{public_url}/mcp",
        client_registration_options=ClientRegistrationOptions(enabled=True),
        revocation_options=RevocationOptions(enabled=True),
        validate_token_resource=False)
    return provider, settings
