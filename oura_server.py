# oura_server.py  (pip install -r requirements.txt)
# MCP server for Oura data.
#   Local (Claude Desktop, stdio):   python oura_server.py
#   Remote (HTTP + OAuth, e.g. Fly): set PUBLIC_URL and ALLOWED_OURA_USER_ID, then run the same file.
# Reads Oura tokens from OURA_TOKEN_FILE (default ~/.oura_tokens.json) and refreshes on 401.
import os, json, asyncio, datetime as dt, httpx
from pathlib import Path
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

TOKEN_FILE = Path(os.environ.get("OURA_TOKEN_FILE", Path.home() / ".oura_tokens.json"))
API = "https://api.ouraring.com/v2/usercollection"
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")  # set => remote mode
TIMEOUT = 30
SIGNED_OUT = ("The Oura sign-in has expired or was revoked. Sign in to Oura again: "
              + ("disconnect and reconnect this connector in Claude." if PUBLIC_URL
                 else "run oura_auth.py."))

if PUBLIC_URL:
    from remote_auth import build_auth
    # Signing in with Oura also hands us fresh Oura tokens; store them like a refresh would.
    provider, auth_settings = build_auth(PUBLIC_URL, lambda tokens: store_tokens(tokens))
    mcp = MCPServer("oura", auth_server_provider=provider, auth=auth_settings)
    provider.install_routes(mcp)
else:
    mcp = MCPServer("oura")

_refresh_lock = asyncio.Lock()

def seed_tokens():
    """On a fresh host, write the initial Oura tokens from OURA_TOKENS_SEED once."""
    seed = os.environ.get("OURA_TOKENS_SEED")
    if seed and not TOKEN_FILE.exists():
        save(json.loads(seed))

def load():  return json.loads(TOKEN_FILE.read_text())

def save(t):
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = TOKEN_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(t, indent=2)); tmp.chmod(0o600)
    tmp.replace(TOKEN_FILE)

async def store_tokens(t):
    # Under the refresh lock, so a refresh in flight cannot overwrite the new sign-in's tokens.
    async with _refresh_lock:
        save(t)

class OuraError(ToolError):
    """An Oura problem explained in plain words, shown to Claude instead of a stack trace."""


async def refresh(stale_access_token):
    # Oura refresh tokens are single-use, so only one refresh may run at a time.
    async with _refresh_lock:
        t = load()
        if t["access_token"] != stale_access_token:
            return t  # another request already refreshed
        async with httpx.AsyncClient(timeout=TIMEOUT) as c:
            r = await c.post("https://api.ouraring.com/oauth/token", data={
                "grant_type": "refresh_token", "refresh_token": t["refresh_token"],
                "client_id": os.environ["OURA_CLIENT_ID"],
                "client_secret": os.environ["OURA_CLIENT_SECRET"]})
        if r.status_code >= 400:
            raise OuraError(SIGNED_OUT)
        new = r.json(); save(new); return new


async def _get(path, params, t):
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as c:
            return await c.get(f"{API}/{path}", params=params,
                               headers={"Authorization": f"Bearer {t['access_token']}"})
    except httpx.HTTPError:
        raise OuraError("Couldn't reach Oura's servers. Try again in a minute.") from None


def _missing_scope(r: httpx.Response) -> bool:
    # Oura answers 401 both for a bad token and for a missing scope; only the text differs.
    # A refresh can't fix a missing scope, and would needlessly use up the single-use refresh token.
    return r.status_code == 401 and "scope" in r.text.lower()


async def fetch(path, **params):
    """GET an Oura collection, refreshing the token once on 401 and following pagination."""
    if not TOKEN_FILE.exists():
        raise OuraError(SIGNED_OUT)
    t, rows, params = load(), [], {k: v for k, v in params.items() if v}
    while True:
        r = await _get(path, params, t)
        if r.status_code == 401 and not _missing_scope(r):
            t = await refresh(t["access_token"])
            r = await _get(path, params, t)
        if _missing_scope(r) or r.status_code == 403:
            raise OuraError(f"Oura refused access to '{path}': the Oura sign-in doesn't include the "
                            "permission (scope) for this data, or it needs an active Oura membership. "
                            "Sign in to Oura again with that scope added"
                            + (" (reconnect this connector in Claude)." if PUBLIC_URL else "."))
        if r.status_code == 401:
            raise OuraError(SIGNED_OUT)
        if r.status_code == 429:
            raise OuraError("Oura's rate limit was hit. Wait a few minutes and try again.")
        if r.status_code == 400:
            raise OuraError(f"Oura rejected the request: {r.text[:200]}")
        if r.status_code >= 500:
            raise OuraError(f"Oura's API is having problems (HTTP {r.status_code}). Try again later.")
        r.raise_for_status()
        body = r.json()
        rows += body.get("data", [])
        if not body.get("next_token"):
            return rows
        params["next_token"] = body["next_token"]


def check_dates(start_date: str, end_date: str):
    try:
        s, e = dt.date.fromisoformat(start_date), dt.date.fromisoformat(end_date)
    except ValueError:
        raise OuraError("Dates must look like YYYY-MM-DD, e.g. 2026-12-20.") from None
    if s > e:
        raise OuraError("start_date must be on or before end_date.")
    return s, e


def minutes(seconds):
    return round(seconds / 60) if isinstance(seconds, (int, float)) else None


@mcp.tool()
async def get_steps(start_date: str, end_date: str) -> list:
    """Daily steps and activity score. Dates are YYYY-MM-DD."""
    check_dates(start_date, end_date)
    rows = await fetch("daily_activity", start_date=start_date, end_date=end_date)
    return [{"day": x["day"], "steps": x.get("steps"), "score": x.get("score")} for x in rows]


@mcp.tool()
async def get_sleep(start_date: str, end_date: str) -> list:
    """Daily sleep scores. Dates are YYYY-MM-DD."""
    check_dates(start_date, end_date)
    rows = await fetch("daily_sleep", start_date=start_date, end_date=end_date)
    return [{"day": x["day"], "score": x.get("score")} for x in rows]


@mcp.tool()
async def get_readiness(start_date: str, end_date: str) -> list:
    """Daily readiness scores. Dates are YYYY-MM-DD."""
    check_dates(start_date, end_date)
    rows = await fetch("daily_readiness", start_date=start_date, end_date=end_date)
    return [{"day": x["day"], "score": x.get("score")} for x in rows]


@mcp.tool()
async def get_temperature(start_date: str, end_date: str) -> list:
    """Nightly body temperature vs your baseline, in °C: the deviation for each night and the
    smoothed multi-day trend, plus Oura's body-temperature readiness contributor (0-100).
    Useful for spotting illness or cycle-related shifts. Dates are YYYY-MM-DD."""
    check_dates(start_date, end_date)
    rows = await fetch("daily_readiness", start_date=start_date, end_date=end_date)
    return [{"day": x["day"], "deviation_c": x.get("temperature_deviation"),
             "trend_deviation_c": x.get("temperature_trend_deviation"),
             "body_temperature_score": (x.get("contributors") or {}).get("body_temperature")}
            for x in rows]


@mcp.tool()
async def get_tags(start_date: str, end_date: str) -> list:
    """Tags logged in the Oura app (e.g. alcohol, caffeine, sickness, custom tags), with start/end
    and any comment. Needs the Oura 'tag' scope. Dates are YYYY-MM-DD."""
    check_dates(start_date, end_date)
    rows = await fetch("enhanced_tag", start_date=start_date, end_date=end_date)
    return [{"tag": x.get("custom_name") or x.get("tag_type_code"), "tag_type_code": x.get("tag_type_code"),
             "start_day": x.get("start_day"), "end_day": x.get("end_day"),
             "start_time": x.get("start_time"), "end_time": x.get("end_time"),
             "comment": x.get("comment")} for x in rows]


@mcp.tool()
async def get_sleep_details(start_date: str, end_date: str) -> list:
    """Each sleep period: time in bed, total/deep/REM/light sleep (minutes), efficiency,
    lowest and average heart rate, average HRV. Dates are YYYY-MM-DD."""
    check_dates(start_date, end_date)
    rows = await fetch("sleep", start_date=start_date, end_date=end_date)
    return [{"day": x.get("day"), "type": x.get("type"),
             "bedtime_start": x.get("bedtime_start"), "bedtime_end": x.get("bedtime_end"),
             "total_sleep_min": minutes(x.get("total_sleep_duration")),
             "deep_min": minutes(x.get("deep_sleep_duration")),
             "rem_min": minutes(x.get("rem_sleep_duration")),
             "light_min": minutes(x.get("light_sleep_duration")),
             "efficiency_pct": x.get("efficiency"),
             "lowest_hr": x.get("lowest_heart_rate"), "average_hr": x.get("average_heart_rate"),
             "average_hrv": x.get("average_hrv")} for x in rows]


@mcp.tool()
async def get_workouts(start_date: str, end_date: str) -> list:
    """Workouts: activity, intensity, calories, distance (m), start and end. Dates are YYYY-MM-DD."""
    check_dates(start_date, end_date)
    rows = await fetch("workout", start_date=start_date, end_date=end_date)
    return [{"day": x.get("day"), "activity": x.get("activity"), "label": x.get("label"),
             "intensity": x.get("intensity"), "calories": x.get("calories"),
             "distance_m": x.get("distance"), "start": x.get("start_datetime"),
             "end": x.get("end_datetime"), "source": x.get("source")} for x in rows]


@mcp.tool()
async def get_heart_rate(start_date: str, end_date: str) -> list:
    """Heart rate per day: min, average and max bpm, and the lowest resting bpm.
    Dates are YYYY-MM-DD; keep ranges short (Oura stores a reading every few minutes)."""
    s, e = check_dates(start_date, end_date)
    rows = await fetch("heartrate", start_datetime=f"{s}T00:00:00",
                       end_datetime=f"{e + dt.timedelta(days=1)}T00:00:00")
    days: dict[str, dict] = {}
    for x in rows:
        day, bpm = str(x.get("timestamp", ""))[:10], x.get("bpm")
        if not day or not isinstance(bpm, (int, float)):
            continue
        d = days.setdefault(day, {"bpm": [], "rest": []})
        d["bpm"].append(bpm)
        if x.get("source") == "rest":
            d["rest"].append(bpm)
    return [{"day": day, "min_bpm": min(d["bpm"]), "avg_bpm": round(sum(d["bpm"]) / len(d["bpm"])),
             "max_bpm": max(d["bpm"]), "lowest_resting_bpm": min(d["rest"]) if d["rest"] else None,
             "readings": len(d["bpm"])} for day, d in sorted(days.items())]


@mcp.tool()
async def get_spo2(start_date: str, end_date: str) -> list:
    """Nightly average blood oxygen (SpO2 %) and breathing disturbance index.
    Needs the Oura 'spo2' scope. Dates are YYYY-MM-DD."""
    check_dates(start_date, end_date)
    rows = await fetch("daily_spo2", start_date=start_date, end_date=end_date)
    return [{"day": x.get("day"), "spo2_avg_pct": (x.get("spo2_percentage") or {}).get("average"),
             "breathing_disturbance_index": x.get("breathing_disturbance_index")} for x in rows]


@mcp.tool()
async def get_stress(start_date: str, end_date: str) -> list:
    """Daytime stress: minutes of high stress and high recovery, and Oura's day summary.
    Needs the Oura 'stress' scope. Dates are YYYY-MM-DD."""
    check_dates(start_date, end_date)
    rows = await fetch("daily_stress", start_date=start_date, end_date=end_date)
    return [{"day": x.get("day"), "stress_high_min": minutes(x.get("stress_high")),
             "recovery_high_min": minutes(x.get("recovery_high")),
             "summary": x.get("day_summary")} for x in rows]


if __name__ == "__main__":
    seed_tokens()
    if PUBLIC_URL:
        mcp.run(transport="streamable-http", host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
    else:
        mcp.run(transport="stdio")
