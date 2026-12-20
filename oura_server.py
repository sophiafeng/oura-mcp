# oura_server.py  (pip install -r requirements.txt)
# MCP server for Oura data.
#   Local (Claude Desktop, stdio):   python oura_server.py
#   Remote (HTTP + OAuth, e.g. Fly): set PUBLIC_URL and MCP_PASSWORD, then run the same file.
# Reads Oura tokens from OURA_TOKEN_FILE (default ~/.oura_tokens.json) and refreshes on 401.
import os, json, asyncio, httpx
from pathlib import Path
from mcp.server.fastmcp import FastMCP

TOKEN_FILE = Path(os.environ.get("OURA_TOKEN_FILE", Path.home() / ".oura_tokens.json"))
API = "https://api.ouraring.com/v2/usercollection"
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")  # set => remote mode

if PUBLIC_URL:
    from remote_auth import build_auth
    provider, auth_settings = build_auth(PUBLIC_URL)
    mcp = FastMCP("oura", auth_server_provider=provider, auth=auth_settings,
                  host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
    provider.install_routes(mcp)
else:
    mcp = FastMCP("oura")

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

async def refresh(stale_access_token):
    # Oura refresh tokens are single-use, so only one refresh may run at a time.
    async with _refresh_lock:
        t = load()
        if t["access_token"] != stale_access_token:
            return t  # another request already refreshed
        async with httpx.AsyncClient() as c:
            r = await c.post("https://api.ouraring.com/oauth/token", data={
                "grant_type": "refresh_token", "refresh_token": t["refresh_token"],
                "client_id": os.environ["OURA_CLIENT_ID"],
                "client_secret": os.environ["OURA_CLIENT_SECRET"]})
            r.raise_for_status()
            new = r.json(); save(new); return new

async def fetch(path, start, end):
    t = load()
    for attempt in range(2):
        async with httpx.AsyncClient() as c:
            r = await c.get(f"{API}/{path}",
                params={"start_date": start, "end_date": end},
                headers={"Authorization": f"Bearer {t['access_token']}"})
        if r.status_code == 401 and attempt == 0:
            t = await refresh(t["access_token"]); continue
        r.raise_for_status(); return r.json()

@mcp.tool()
async def get_steps(start_date: str, end_date: str) -> list:
    """Daily steps and activity score. Dates are YYYY-MM-DD."""
    d = await fetch("daily_activity", start_date, end_date)
    return [{"day": x["day"], "steps": x["steps"], "score": x.get("score")} for x in d["data"]]

@mcp.tool()
async def get_sleep(start_date: str, end_date: str) -> list:
    """Daily sleep scores. Dates are YYYY-MM-DD."""
    d = await fetch("daily_sleep", start_date, end_date)
    return [{"day": x["day"], "score": x.get("score")} for x in d["data"]]

@mcp.tool()
async def get_readiness(start_date: str, end_date: str) -> list:
    """Daily readiness scores. Dates are YYYY-MM-DD."""
    d = await fetch("daily_readiness", start_date, end_date)
    return [{"day": x["day"], "score": x.get("score")} for x in d["data"]]

if __name__ == "__main__":
    seed_tokens()
    mcp.run(transport="streamable-http" if PUBLIC_URL else "stdio")
