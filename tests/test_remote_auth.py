"""Tests for the remote sign-in (remote_auth.py). Runs fully offline, in-process; Oura is faked."""
import base64, hashlib, secrets, urllib.parse as up
import httpx, pytest
from mcp.server.mcpserver import MCPServer
import remote_auth

pytestmark = pytest.mark.anyio

BASE = "https://oura.test"
CB = "https://claude.ai/api/mcp/auth_callback"
OWNER_ID = "owner-oura-id"


class FakeOura:
    """Stands in for Oura's OAuth token endpoint and personal_info. `user_id` is who signs in."""
    def __init__(self):
        self.user_id = OWNER_ID
        self.personal_status = 200
        self.token_requests: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth/token":
            form = dict(httpx.QueryParams(request.content.decode()))
            self.token_requests.append(form)
            if form.get("code") != "oura-code" or form.get("client_secret") != "secret":
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": "oura-access", "refresh_token": "oura-refresh",
                                             "expires_in": 86400, "token_type": "bearer"})
        if request.url.path == "/v2/usercollection/personal_info":
            if request.headers.get("authorization") != "Bearer oura-access":
                return httpx.Response(401)
            if self.personal_status != 200:
                return httpx.Response(self.personal_status)
            return httpx.Response(200, json={"id": self.user_id, "age": 30})
        return httpx.Response(404)


@pytest.fixture
def oura():
    return FakeOura()


@pytest.fixture
def saved():
    return []  # Oura tokens handed to the server by each successful sign-in


@pytest.fixture
def server(tmp_path, monkeypatch, oura, saved):
    monkeypatch.setenv("OURA_CLIENT_ID", "client-id")
    monkeypatch.setenv("OURA_CLIENT_SECRET", "secret")
    monkeypatch.setenv("ALLOWED_OURA_USER_ID", OWNER_ID)
    monkeypatch.setenv("AUTH_STATE_FILE", str(tmp_path / "auth_state.json"))
    monkeypatch.delenv("ALLOWED_REDIRECT_URIS", raising=False)
    monkeypatch.delenv("OURA_SCOPES", raising=False)

    async def store(tokens):
        saved.append(tokens)

    provider, settings = remote_auth.build_auth(BASE, store)
    provider._http_client = lambda: httpx.AsyncClient(transport=httpx.MockTransport(oura.handler))
    mcp = MCPServer("oura-test", auth_server_provider=provider, auth=settings)
    provider.install_routes(mcp)
    return provider, mcp.streamable_http_app()


@pytest.fixture
async def http(server):
    _, app = server
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as c:
        yield c


async def register(http, redirect=CB):
    return await http.post("/register", json={"redirect_uris": [redirect], "token_endpoint_auth_method": "none"})


async def start_signin(http, client_id):
    """Begin an OAuth sign-in and follow it to Oura; return (Oura authorize URL, PKCE verifier)."""
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    r = await http.get("/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": CB,
        "code_challenge": challenge, "code_challenge_method": "S256", "state": "st"})
    assert r.status_code == 302
    start = up.urlparse(r.headers["location"])
    assert f"{start.scheme}://{start.netloc}{start.path}" == f"{BASE}/oura/start"
    r = await http.get(r.headers["location"])  # sets the browser-binding cookie
    assert r.status_code == 302
    return up.urlparse(r.headers["location"]), verifier


def oura_state(oura_url):
    return up.parse_qs(oura_url.query)["state"][0]


async def oura_redirects_back(http, state, code="oura-code"):
    """What the browser does after the user approves on Oura's page."""
    return await http.get("/oura/callback", params={"code": code, "state": state})


async def full_signin(http):
    client_id = (await register(http)).json()["client_id"]
    oura_url, verifier = await start_signin(http, client_id)
    r = await oura_redirects_back(http, oura_state(oura_url))
    assert r.status_code == 302, r.text
    code = up.parse_qs(up.urlparse(r.headers["location"]).query)["code"][0]
    tok = await http.post("/token", data={"grant_type": "authorization_code", "code": code,
                                          "redirect_uri": CB, "client_id": client_id, "code_verifier": verifier})
    return client_id, code, verifier, tok


async def test_mcp_endpoint_requires_token(http):
    r = await http.post("/mcp", json={})
    assert r.status_code == 401


async def test_register_rejects_non_claude_redirect(http):
    assert (await register(http, "https://evil.example/cb")).status_code == 400
    assert (await register(http)).status_code == 201


async def test_authorize_sends_browser_to_oura(http):
    client_id = (await register(http)).json()["client_id"]
    oura_url, _ = await start_signin(http, client_id)
    assert f"{oura_url.scheme}://{oura_url.netloc}{oura_url.path}" == remote_auth.OURA_AUTHORIZE_URL
    q = up.parse_qs(oura_url.query)
    assert q["client_id"] == ["client-id"]
    assert q["redirect_uri"] == [f"{BASE}/oura/callback"]
    assert "personal" in q["scope"][0].split()
    assert len(q["state"][0]) >= 32
    assert "secret" not in oura_url.query


async def test_start_page_cannot_be_framed_and_cookie_is_locked_down(http):
    client_id = (await register(http)).json()["client_id"]
    r = await http.get("/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": CB,
        "code_challenge": "x" * 43, "code_challenge_method": "S256", "state": "st"})
    r = await http.get(r.headers["location"])
    assert r.headers["x-frame-options"] == "DENY"
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "secure" in cookie and "samesite=lax" in cookie


async def test_unknown_state_is_rejected(http, saved):
    assert (await http.get("/oura/start?state=made-up")).status_code == 400
    r = await oura_redirects_back(http, "made-up")
    assert r.status_code == 400
    assert r.headers["x-frame-options"] == "DENY"
    assert saved == []


async def test_callback_in_another_browser_is_rejected(server, http, oura, saved):
    """Login CSRF: a valid state without the cookie set by /oura/start must not complete."""
    _, app = server
    client_id = (await register(http)).json()["client_id"]
    oura_url, _ = await start_signin(http, client_id)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as other:
        r = await oura_redirects_back(other, oura_state(oura_url))
    assert r.status_code == 400
    assert oura.token_requests == [] and saved == []


async def test_allowed_user_gets_working_token_and_oura_tokens_are_saved(server, http, oura, saved):
    provider, _ = server
    _, _, _, tok = await full_signin(http)
    assert tok.status_code == 200
    assert await provider.load_access_token(tok.json()["access_token"]) is not None
    assert await provider.load_access_token("not-a-token") is None
    assert saved == [{"access_token": "oura-access", "refresh_token": "oura-refresh",
                      "expires_in": 86400, "token_type": "bearer"}]
    assert oura.token_requests[0]["redirect_uri"] == f"{BASE}/oura/callback"


async def test_other_oura_user_is_refused(http, oura, saved):
    oura.user_id = "someone-else"
    client_id = (await register(http)).json()["client_id"]
    oura_url, _ = await start_signin(http, client_id)
    r = await oura_redirects_back(http, oura_state(oura_url))
    assert r.status_code == 403
    assert "not allowed" in r.text and "someone-else" in r.text
    assert "location" not in r.headers
    assert saved == []  # an intruder's Oura tokens must never replace yours


async def test_missing_personal_permission_is_explained(http, oura, saved):
    oura.personal_status = 403
    client_id = (await register(http)).json()["client_id"]
    oura_url, _ = await start_signin(http, client_id)
    r = await oura_redirects_back(http, oura_state(oura_url))
    assert r.status_code == 403 and "personal" in r.text
    assert saved == []


async def test_oura_rejecting_code_shows_error(http, saved):
    client_id = (await register(http)).json()["client_id"]
    oura_url, _ = await start_signin(http, client_id)
    r = await oura_redirects_back(http, oura_state(oura_url), code="bad-code")
    assert r.status_code == 502 and saved == []


async def test_user_cancelling_on_oura_shows_error(http, oura):
    client_id = (await register(http)).json()["client_id"]
    oura_url, _ = await start_signin(http, client_id)
    r = await http.get("/oura/callback", params={"error": "access_denied", "state": oura_state(oura_url)})
    assert r.status_code == 400
    assert oura.token_requests == []


async def test_state_is_single_use(http):
    client_id = (await register(http)).json()["client_id"]
    oura_url, _ = await start_signin(http, client_id)
    state = oura_state(oura_url)
    assert (await oura_redirects_back(http, state)).status_code == 302
    assert (await oura_redirects_back(http, state)).status_code == 400


async def test_redirect_keeps_state(http):
    client_id = (await register(http)).json()["client_id"]
    oura_url, _ = await start_signin(http, client_id)
    r = await oura_redirects_back(http, oura_state(oura_url))
    loc = up.urlparse(r.headers["location"])
    assert f"{loc.scheme}://{loc.netloc}{loc.path}" == CB
    assert up.parse_qs(loc.query)["state"] == ["st"]


async def test_code_cannot_be_reused(http):
    client_id, code, verifier, _ = await full_signin(http)
    again = await http.post("/token", data={"grant_type": "authorization_code", "code": code,
                                            "redirect_uri": CB, "client_id": client_id, "code_verifier": verifier})
    assert again.status_code == 400


async def test_refresh_rotates_tokens(server, http):
    provider, _ = server
    client_id, _, _, tok = await full_signin(http)
    old = tok.json()
    r = await http.post("/token", data={"grant_type": "refresh_token",
                                        "refresh_token": old["refresh_token"], "client_id": client_id})
    assert r.status_code == 200
    assert await provider.load_access_token(old["access_token"]) is None   # old access token dead
    reuse = await http.post("/token", data={"grant_type": "refresh_token",
                                            "refresh_token": old["refresh_token"], "client_id": client_id})
    assert reuse.status_code == 400                                          # old refresh token dead


async def test_tokens_stored_only_as_hashes(server, http, tmp_path):
    _, _, _, tok = await full_signin(http)
    stored = (tmp_path / "auth_state.json").read_text()
    body = tok.json()
    assert body["access_token"] not in stored and body["refresh_token"] not in stored


async def test_tokens_survive_restart(server, http, saved):
    _, _, _, tok = await full_signin(http)

    async def store(tokens):
        saved.append(tokens)

    restarted, _ = remote_auth.build_auth(BASE, store)  # same state file, fresh process
    assert await restarted.load_access_token(tok.json()["access_token"]) is not None


@pytest.mark.parametrize("var", ["ALLOWED_OURA_USER_ID", "OURA_CLIENT_ID", "OURA_CLIENT_SECRET"])
def test_missing_config_refused(monkeypatch, tmp_path, var):
    for k in ("ALLOWED_OURA_USER_ID", "OURA_CLIENT_ID", "OURA_CLIENT_SECRET"):
        monkeypatch.setenv(k, "x")
    monkeypatch.setenv(var, " ")
    monkeypatch.setenv("AUTH_STATE_FILE", str(tmp_path / "s.json"))

    async def store(_):
        pass

    with pytest.raises(SystemExit, match=var):
        remote_auth.build_auth(BASE, store)
