# oura_auth.py  (pip install httpx)
# One-time OAuth sign-in: opens Oura's allow page, catches the code at
# localhost:8080/callback, trades it for tokens, saves them to ~/.oura_tokens.json,
# and prints your Oura user ID (the value for ALLOWED_OURA_USER_ID in remote mode).
import os, sys, json, secrets, webbrowser, urllib.parse, httpx
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path

CLIENT_ID = os.environ.get("OURA_CLIENT_ID", "")
CLIENT_SECRET = os.environ.get("OURA_CLIENT_SECRET", "")
if not (CLIENT_ID and CLIENT_SECRET):
    sys.exit("Set OURA_CLIENT_ID and OURA_CLIENT_SECRET first "
             "(on a Mac: ./with-oura-creds.sh .venv/bin/python oura_auth.py).")
REDIRECT = "http://localhost:8080/callback"
# Use the scope names exactly as Oura's developer page lists them for your app
SCOPES = os.environ.get("OURA_SCOPES", "personal daily heartrate workout stress spo2 tag")
TOKEN_FILE = Path.home() / ".oura_tokens.json"
STATE = secrets.token_urlsafe(16)
result = {}

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        if q.get("state", [""])[0] != STATE:
            self.send_response(400); self.end_headers()
            self.wfile.write(b"State mismatch. Try again."); return
        result["code"] = q.get("code", [""])[0]
        result["error"] = q.get("error", [""])[0]
        self.send_response(200); self.end_headers()
        self.wfile.write(b"Sign-in cancelled. You can close this tab." if not result["code"]
                         else b"Done. You can close this tab.")
    def log_message(self, *a): pass

params = urllib.parse.urlencode({
    "response_type": "code", "client_id": CLIENT_ID,
    "redirect_uri": REDIRECT, "scope": SCOPES, "state": STATE})
webbrowser.open(f"https://cloud.ouraring.com/oauth/authorize?{params}")

server = HTTPServer(("localhost", 8080), Handler)
while "code" not in result:
    server.handle_request()

if not result["code"]:
    sys.exit(f"Oura sign-in was cancelled ({result['error'] or 'no code returned'}). Run this again to retry.")

r = httpx.post("https://api.ouraring.com/oauth/token", data={
    "grant_type": "authorization_code", "code": result["code"],
    "redirect_uri": REDIRECT,
    "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET})
if r.status_code != 200:
    sys.exit(f"Oura didn't accept the sign-in (HTTP {r.status_code}): {r.text[:200]}")
# Create the file private from the start, so the tokens are never readable by others.
fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    f.write(json.dumps(r.json(), indent=2))
TOKEN_FILE.chmod(0o600)
print(f"Saved tokens to {TOKEN_FILE}")
me = httpx.get("https://api.ouraring.com/v2/usercollection/personal_info",
               headers={"Authorization": f"Bearer {r.json()['access_token']}"})
if me.status_code == 200:
    print(f"Your Oura user ID: {me.json()['id']}")
else:
    print("Could not read your Oura user ID (was the 'personal' permission allowed?)")
