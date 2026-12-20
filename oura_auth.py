# oura_auth.py  (pip install httpx)
# One-time OAuth sign-in: opens Oura's allow page, catches the code at
# localhost:8080/callback, trades it for tokens, saves them to ~/.oura_tokens.json,
# and prints your Oura user ID (the value for ALLOWED_OURA_USER_ID in remote mode).
import os, json, secrets, webbrowser, urllib.parse, httpx
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path

CLIENT_ID = os.environ["OURA_CLIENT_ID"]
CLIENT_SECRET = os.environ["OURA_CLIENT_SECRET"]
REDIRECT = "http://localhost:8080/callback"
# Use the scope names exactly as Oura's developer page lists them for your app
SCOPES = os.environ.get("OURA_SCOPES", "personal daily heartrate workout stress spo2")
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
        self.send_response(200); self.end_headers()
        self.wfile.write(b"Done. You can close this tab.")
    def log_message(self, *a): pass

params = urllib.parse.urlencode({
    "response_type": "code", "client_id": CLIENT_ID,
    "redirect_uri": REDIRECT, "scope": SCOPES, "state": STATE})
webbrowser.open(f"https://cloud.ouraring.com/oauth/authorize?{params}")

server = HTTPServer(("localhost", 8080), Handler)
while "code" not in result:
    server.handle_request()

r = httpx.post("https://api.ouraring.com/oauth/token", data={
    "grant_type": "authorization_code", "code": result["code"],
    "redirect_uri": REDIRECT,
    "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET})
r.raise_for_status()
TOKEN_FILE.write_text(json.dumps(r.json(), indent=2))
TOKEN_FILE.chmod(0o600)
print(f"Saved tokens to {TOKEN_FILE}")
me = httpx.get("https://api.ouraring.com/v2/usercollection/personal_info",
               headers={"Authorization": f"Bearer {r.json()['access_token']}"})
if me.status_code == 200:
    print(f"Your Oura user ID: {me.json()['id']}")
else:
    print("Could not read your Oura user ID (was the 'personal' permission allowed?)")
