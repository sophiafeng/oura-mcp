"""Tests for the Oura tools and token refresh (oura_server.py). Oura's API is faked; no network."""
import asyncio, json
import httpx, pytest
import oura_server

pytestmark = pytest.mark.anyio


class FakeOura:
    """Stands in for api.ouraring.com. Only `valid_token` is accepted; refresh tokens are single-use."""
    def __init__(self):
        self.valid_token, self.refresh_token = "access-1", "refresh-1"
        self.refresh_calls = 0

    async def handler(self, request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.01)  # like a real network: lets concurrent requests overlap
        if request.url.path == "/oauth/token":
            form = dict(httpx.QueryParams(request.content.decode()))
            if form.get("refresh_token") != self.refresh_token:
                return httpx.Response(400, json={"error": "invalid_grant"})
            self.refresh_calls += 1
            n = self.refresh_calls + 1
            self.valid_token, self.refresh_token = f"access-{n}", f"refresh-{n}"
            return httpx.Response(200, json={"access_token": self.valid_token, "refresh_token": self.refresh_token})
        if request.headers.get("authorization") != f"Bearer {self.valid_token}":
            return httpx.Response(401)
        kind = request.url.path.rsplit("/", 1)[-1]
        row = {"day": "2026-12-19", "score": 95}
        if kind == "daily_activity":
            row["steps"] = 8000
        return httpx.Response(200, json={"data": [row]})


@pytest.fixture
def oura(tmp_path, monkeypatch):
    fake = FakeOura()
    real_client = httpx.AsyncClient
    monkeypatch.setattr(oura_server.httpx, "AsyncClient",
                        lambda *a, **k: real_client(transport=httpx.MockTransport(fake.handler)))
    monkeypatch.setattr(oura_server, "TOKEN_FILE", tmp_path / "tokens.json")
    monkeypatch.setattr(oura_server, "_refresh_lock", asyncio.Lock())
    monkeypatch.setenv("OURA_CLIENT_ID", "id")
    monkeypatch.setenv("OURA_CLIENT_SECRET", "secret")
    oura_server.save({"access_token": "access-1", "refresh_token": "refresh-1"})
    return fake


async def test_tools_return_expected_fields(oura):
    assert await oura_server.get_sleep("2026-12-19", "2026-12-19") == [{"day": "2026-12-19", "score": 95}]
    assert await oura_server.get_readiness("2026-12-19", "2026-12-19") == [{"day": "2026-12-19", "score": 95}]
    assert await oura_server.get_steps("2026-12-19", "2026-12-19") == [{"day": "2026-12-19", "steps": 8000, "score": 95}]


async def test_expired_token_is_refreshed_and_saved(oura):
    oura.valid_token = "expired"  # the saved access token is now rejected, forcing a refresh
    result = await oura_server.get_sleep("2026-12-19", "2026-12-19")
    assert result[0]["score"] == 95
    saved = json.loads(oura_server.TOKEN_FILE.read_text())
    assert saved["refresh_token"] == oura.refresh_token != "refresh-1"
    assert oura.refresh_calls == 1


async def test_concurrent_requests_refresh_only_once(oura):
    oura.valid_token = "expired-everywhere"
    results = await asyncio.gather(*[oura_server.get_sleep("2026-12-19", "2026-12-19") for _ in range(5)])
    assert all(r[0]["score"] == 95 for r in results)
    assert oura.refresh_calls == 1  # a second refresh would have used a dead single-use token


async def test_token_file_is_private(oura):
    assert oura_server.TOKEN_FILE.stat().st_mode & 0o777 == 0o600


def test_seed_tokens_writes_once(tmp_path, monkeypatch):
    monkeypatch.setattr(oura_server, "TOKEN_FILE", tmp_path / "tokens.json")
    monkeypatch.setenv("OURA_TOKENS_SEED", json.dumps({"access_token": "a", "refresh_token": "r"}))
    oura_server.seed_tokens()
    assert json.loads(oura_server.TOKEN_FILE.read_text())["access_token"] == "a"
    oura_server.save({"access_token": "newer", "refresh_token": "r2"})
    oura_server.seed_tokens()  # must not overwrite newer tokens with the stale seed
    assert json.loads(oura_server.TOKEN_FILE.read_text())["access_token"] == "newer"
