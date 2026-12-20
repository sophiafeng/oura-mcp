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


# ---- new tools, pagination and friendly errors ----

def route(oura, path, response):
    """Make the fake Oura answer `path` with a fixed response (status, json or text)."""
    original = oura.handler
    async def handler(request):
        if request.url.path.endswith("/" + path):
            status, body = response(request) if callable(response) else response
            if isinstance(body, str):
                return httpx.Response(status, text=body)
            return httpx.Response(status, json=body)
        return await original(request)
    oura.handler = handler


async def test_pagination_follows_next_token(oura):
    def pages(request):
        if "next_token" in request.url.params:
            return 200, {"data": [{"day": "2026-12-20", "score": 80}]}
        return 200, {"data": [{"day": "2026-12-19", "score": 90}], "next_token": "p2"}
    route(oura, "daily_sleep", pages)
    assert [r["day"] for r in await oura_server.get_sleep("2026-12-19", "2026-12-20")] == ["2026-12-19", "2026-12-20"]


async def test_missing_scope_does_not_refresh(oura):
    route(oura, "daily_spo2", (401, '{"detail":"Token is not authorized access spo2 scope."}'))
    with pytest.raises(oura_server.OuraError, match="permission"):
        await oura_server.get_spo2("2026-12-19", "2026-12-20")
    assert oura.refresh_calls == 0  # refresh tokens are single-use: never waste one


async def test_revoked_sign_in_gives_clear_message(oura):
    oura.valid_token = "expired"
    oura.refresh_token = "something-else"  # refresh will be rejected too
    with pytest.raises(oura_server.OuraError, match="sign-in has expired"):
        await oura_server.get_sleep("2026-12-19", "2026-12-20")


async def test_rate_limit_and_outage_messages(oura):
    route(oura, "daily_sleep", (429, {}))
    with pytest.raises(oura_server.OuraError, match="rate limit"):
        await oura_server.get_sleep("2026-12-19", "2026-12-20")
    route(oura, "daily_readiness", (503, {}))
    with pytest.raises(oura_server.OuraError, match="having problems"):
        await oura_server.get_readiness("2026-12-19", "2026-12-20")


async def test_network_failure_message(oura):
    async def boom(request):
        raise httpx.ConnectError("down")
    oura.handler = boom
    with pytest.raises(oura_server.OuraError, match="Couldn't reach"):
        await oura_server.get_sleep("2026-12-19", "2026-12-20")


@pytest.mark.parametrize("start,end,msg", [("2026-13-01", "2026-12-20", "YYYY-MM-DD"),
                                           ("12/19/2026", "2026-12-20", "YYYY-MM-DD"),
                                           ("2026-12-20", "2026-12-01", "on or before")])
async def test_bad_dates_rejected_before_calling_oura(oura, start, end, msg):
    with pytest.raises(oura_server.OuraError, match=msg):
        await oura_server.get_sleep(start, end)


async def test_not_signed_in(oura):
    oura_server.TOKEN_FILE.unlink()
    with pytest.raises(oura_server.OuraError, match="sign-in"):
        await oura_server.get_sleep("2026-12-19", "2026-12-20")


async def test_heart_rate_summarised_per_day(oura):
    route(oura, "heartrate", (200, {"data": [
        {"timestamp": "2026-12-19T03:00:00+00:00", "bpm": 55, "source": "rest"},
        {"timestamp": "2026-12-19T12:00:00+00:00", "bpm": 95, "source": "awake"},
        {"timestamp": "2026-12-20T12:00:00+00:00", "bpm": 70, "source": "awake"}]}))
    assert await oura_server.get_heart_rate("2026-12-19", "2026-12-20") == [
        {"day": "2026-12-19", "min_bpm": 55, "avg_bpm": 75, "max_bpm": 95, "lowest_resting_bpm": 55, "readings": 2},
        {"day": "2026-12-20", "min_bpm": 70, "avg_bpm": 70, "max_bpm": 70, "lowest_resting_bpm": None, "readings": 1}]


async def test_sleep_details_in_minutes(oura):
    route(oura, "sleep", (200, {"data": [{"day": "2026-12-19", "type": "long_sleep",
        "total_sleep_duration": 27000, "deep_sleep_duration": 5400, "rem_sleep_duration": 6000,
        "light_sleep_duration": 15600, "efficiency": 91, "average_hrv": 40}]}))
    [row] = await oura_server.get_sleep_details("2026-12-19", "2026-12-19")
    assert (row["total_sleep_min"], row["deep_min"], row["rem_min"], row["light_min"]) == (450, 90, 100, 260)
    assert row["efficiency_pct"] == 91 and row["average_hrv"] == 40


async def test_workouts_stress_spo2_shapes(oura):
    route(oura, "workout", (200, {"data": [{"day": "2026-12-19", "activity": "walking", "calories": 40, "distance": 1100}]}))
    route(oura, "daily_stress", (200, {"data": [{"day": "2026-12-19", "stress_high": 3600, "recovery_high": 900, "day_summary": "normal"}]}))
    route(oura, "daily_spo2", (200, {"data": [{"day": "2026-12-19", "spo2_percentage": {"average": 97.1}, "breathing_disturbance_index": 3}]}))
    assert (await oura_server.get_workouts("2026-12-19", "2026-12-19"))[0]["distance_m"] == 1100
    assert (await oura_server.get_stress("2026-12-19", "2026-12-19"))[0]["stress_high_min"] == 60
    assert (await oura_server.get_spo2("2026-12-19", "2026-12-19"))[0]["spo2_avg_pct"] == 97.1


async def test_store_tokens_replaces_saved_tokens(oura):
    """Remote sign-in hands over fresh Oura tokens; they become the ones used and refreshed."""
    await oura_server.store_tokens({"access_token": "from-signin", "refresh_token": "r-signin"})
    assert json.loads(oura_server.TOKEN_FILE.read_text())["access_token"] == "from-signin"
    assert oura_server.TOKEN_FILE.stat().st_mode & 0o777 == 0o600


async def test_temperature_from_readiness(oura):
    route(oura, "daily_readiness", (200, {"data": [{"day": "2026-12-19", "score": 80,
        "temperature_deviation": 0.31, "temperature_trend_deviation": 0.12,
        "contributors": {"body_temperature": 88}}]}))
    assert await oura_server.get_temperature("2026-12-19", "2026-12-19") == [
        {"day": "2026-12-19", "deviation_c": 0.31, "trend_deviation_c": 0.12, "body_temperature_score": 88}]


async def test_tags_prefer_custom_name(oura):
    route(oura, "enhanced_tag", (200, {"data": [
        {"tag_type_code": "tag_generic_alcohol", "start_day": "2026-12-19", "comment": "wine"},
        {"tag_type_code": "custom", "custom_name": "Late dinner", "start_day": "2026-12-19"}]}))
    rows = await oura_server.get_tags("2026-12-19", "2026-12-19")
    assert [r["tag"] for r in rows] == ["tag_generic_alcohol", "Late dinner"]
    assert rows[0]["comment"] == "wine"
