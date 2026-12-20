"""Tests for the remote sign-in (remote_auth.py). Runs fully offline, in-process."""
import base64, hashlib, json, secrets, urllib.parse as up
import httpx, pytest
from mcp.server.fastmcp import FastMCP
import remote_auth

pytestmark = pytest.mark.anyio

BASE = "https://oura.test"
CB = "https://claude.ai/api/mcp/auth_callback"
PASSWORD = "correct-horse-battery-staple"


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_PASSWORD", PASSWORD)
    monkeypatch.setenv("AUTH_STATE_FILE", str(tmp_path / "auth_state.json"))
    monkeypatch.delenv("ALLOWED_REDIRECT_URIS", raising=False)
    monkeypatch.setattr(remote_auth, "FAIL_DELAY", 0)
    provider, settings = remote_auth.build_auth(BASE)
    mcp = FastMCP("oura-test", auth_server_provider=provider, auth=settings)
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
    """Begin an OAuth sign-in; return (login request id, PKCE verifier)."""
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    r = await http.get("/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": CB,
        "code_challenge": challenge, "code_challenge_method": "S256", "state": "st"})
    assert r.status_code == 302
    req = up.parse_qs(up.urlparse(r.headers["location"]).query)["req"][0]
    return req, verifier


async def login(http, req, password, ip=None):
    headers = {"Fly-Client-IP": ip} if ip else {}
    return await http.post("/login", data={"req": req, "password": password}, headers=headers)


async def full_signin(http):
    client_id = (await register(http)).json()["client_id"]
    req, verifier = await start_signin(http, client_id)
    r = await login(http, req, PASSWORD)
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


async def test_login_page_cannot_be_framed(http):
    client_id = (await register(http)).json()["client_id"]
    req, _ = await start_signin(http, client_id)
    r = await http.get(f"/login?req={req}")
    assert r.status_code == 200
    assert r.headers["x-frame-options"] == "DENY"
    assert "claude.ai" in r.text  # tells you where access is going


async def test_unknown_login_request_is_rejected(http):
    assert (await http.get("/login?req=made-up")).status_code == 400
    assert (await login(http, "made-up", PASSWORD)).status_code == 400


async def test_wrong_password_is_rejected(http):
    client_id = (await register(http)).json()["client_id"]
    req, _ = await start_signin(http, client_id)
    assert (await login(http, req, "nope")).status_code == 401


async def test_full_signin_issues_working_token(server, http):
    provider, _ = server
    _, _, _, tok = await full_signin(http)
    assert tok.status_code == 200
    body = tok.json()
    assert await provider.load_access_token(body["access_token"]) is not None
    assert await provider.load_access_token("not-a-token") is None


async def test_redirect_keeps_state(http):
    client_id = (await register(http)).json()["client_id"]
    req, _ = await start_signin(http, client_id)
    r = await login(http, req, PASSWORD)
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


async def test_tokens_survive_restart(server, http, tmp_path):
    _, _, _, tok = await full_signin(http)
    restarted, _ = remote_auth.build_auth(BASE)  # same state file, fresh process
    assert await restarted.load_access_token(tok.json()["access_token"]) is not None


async def test_lockout_is_per_ip(http, monkeypatch):
    monkeypatch.setenv("FLY_APP_NAME", "test")  # trust Fly-Client-IP, as on Fly
    client_id = (await register(http)).json()["client_id"]
    req, _ = await start_signin(http, client_id)
    attacker, owner = "203.0.113.9", "198.51.100.7"
    for _ in range(remote_auth.LOCK_AFTER):
        assert (await login(http, req, "guess", attacker)).status_code == 401
    assert (await login(http, req, PASSWORD, attacker)).status_code == 429   # locked even with right pw
    assert (await login(http, req, PASSWORD, owner)).status_code == 302      # owner unaffected


async def test_client_ip_header_ignored_off_fly(http, monkeypatch):
    monkeypatch.delenv("FLY_APP_NAME", raising=False)
    client_id = (await register(http)).json()["client_id"]
    req, _ = await start_signin(http, client_id)
    # Rotating a forged header must not dodge the lockout when not behind Fly's proxy.
    for i in range(remote_auth.LOCK_AFTER):
        await login(http, req, "guess", f"10.0.0.{i}")
    assert (await login(http, req, PASSWORD, "10.0.0.99")).status_code == 429


def test_short_password_refused(monkeypatch, tmp_path):
    monkeypatch.setenv("MCP_PASSWORD", "short")
    monkeypatch.setenv("AUTH_STATE_FILE", str(tmp_path / "s.json"))
    with pytest.raises(SystemExit):
        remote_auth.build_auth(BASE)
