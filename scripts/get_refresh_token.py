#!/usr/bin/env python3
"""One-time helper that turns a Google OAuth sign-in into a permanent YT_REFRESH_TOKEN.

Usage (inside Codespaces, after YT_CLIENT_ID and YT_CLIENT_SECRET are exported):

    export YT_CLIENT_ID="..."; export YT_CLIENT_SECRET="..."
    python3 scripts/get_refresh_token.py --out /tmp/yt_token.txt
    gh secret set YT_REFRESH_TOKEN < /tmp/yt_token.txt && rm -f /tmp/yt_token.txt

The token is written to a 0600 file, never printed to the terminal, so it does
not land in logs or chat. If the localhost redirect does not load in a cloud
browser, copy the full URL from the address bar and re-run with --code "<url>".
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.force-ssl",
]
REDIRECT_URI = "http://localhost:8765/"
TOKEN_URL = "https://oauth2.googleapis.com/token"


def auth_url(client_id: str, state: str) -> str:
    params = {
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": state,
    }
    return "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(params)


class Catcher(BaseHTTPRequestHandler):
    code: str | None = None
    state: str | None = None
    error: str | None = None

    def do_GET(self):  # noqa: N802
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        Catcher.code = (query.get("code") or [None])[0]
        Catcher.state = (query.get("state") or [None])[0]
        Catcher.error = (query.get("error") or [None])[0]
        body = b"<h2>Authorisation received. You can close this tab.</h2>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # silence the default request log
        return


def exchange(client_id: str, client_secret: str, code: str) -> dict:
    data = urllib.parse.urlencode({
        "code": code,
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": REDIRECT_URI,
        "grant_type": "authorization_code",
    }).encode()
    req = urllib.request.Request(TOKEN_URL, data=data, method="POST")
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode())


def extract_code(value: str) -> str:
    if value.startswith("http"):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(value).query)
        return (q.get("code") or [""])[0]
    return value


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="yt_token.txt", help="where to write the refresh token")
    ap.add_argument("--code", help="paste the full redirect URL (or just the code) instead of using localhost")
    ap.add_argument("--timeout", type=int, default=900)
    args = ap.parse_args()

    client_id = os.environ.get("YT_CLIENT_ID", "").strip()
    client_secret = os.environ.get("YT_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        print("Set YT_CLIENT_ID and YT_CLIENT_SECRET in the environment first.", file=sys.stderr)
        return 2

    if args.code:
        code = extract_code(args.code.strip())
        if not code:
            print("No ?code= value found in that input.", file=sys.stderr)
            return 2
    else:
        state = secrets.token_urlsafe(16)
        url = auth_url(client_id, state)
        print("\n1. Open this URL in your browser and sign in with the YouTube channel's Google account:\n")
        print(url)
        print("\n2. Approve the two YouTube permissions. The page then redirects to localhost:8765.")
        print("   In Codespaces, the forwarded localhost tab opens by itself. If it shows a blank page,")
        print("   copy the whole address bar URL and re-run with: --code \"<that url>\"\n")
        server = HTTPServer(("127.0.0.1", 8765), Catcher)
        server.timeout = args.timeout
        while Catcher.code is None and Catcher.error is None:
            server.handle_request()
        server.server_close()
        if Catcher.error:
            print(f"Google returned an error: {Catcher.error}", file=sys.stderr)
            return 1
        if Catcher.state != state:
            print("State mismatch; aborting for safety. Run the script again.", file=sys.stderr)
            return 1
        code = Catcher.code or ""

    try:
        tokens = exchange(client_id, client_secret, code)
    except Exception as e:
        print(f"Token exchange failed: {e}", file=sys.stderr)
        return 1

    refresh = tokens.get("refresh_token")
    if not refresh:
        print("Google did not return a refresh_token. Re-run with prompt=consent (this script sets it) "
              "and make sure you are not reusing a token you already granted.", file=sys.stderr)
        return 1

    out = Path(args.out)
    out.write_text(refresh, encoding="utf-8")
    out.chmod(0o600)
    print(f"Refresh token saved to {out} (hidden, mode 600).")
    print("Next: gh secret set YT_REFRESH_TOKEN < " + str(out) + " && rm -f " + str(out))
    print(f"Granted scopes: {tokens.get('scope', ' '.join(SCOPES))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
