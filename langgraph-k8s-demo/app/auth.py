"""Authentication for the AI-ops pilot's HTTP surface (dashboard, API, chat), enabled when DASHBOARD_TOKEN
is set - i.e. on the pilot, not on the interview demo agent.

Every route except /healthz and /login needs either:
  - header X-AIOps-Token: <token>          (scripts, API clients), or
  - the session cookie set by /login       (browsers; HttpOnly, SameSite=Strict, Secure over HTTPS).
Cookie-authenticated non-GET requests must also come from the same origin (CSRF guard).

The cookie holds an HMAC of the token, never the token itself; rotating DASHBOARD_TOKEN logs everyone out.
"""
import hashlib
import hmac
import os
from urllib.parse import urlparse

TOKEN = os.environ.get("DASHBOARD_TOKEN", "")
COOKIE = "aiops_session"
PUBLIC = {"/healthz", "/login"}
SESSION_HOURS = 12


def enabled():
    return bool(TOKEN)


def session_value():
    return hmac.new(TOKEN.encode(), b"aiops-session-v1", hashlib.sha256).hexdigest()


def token_ok(token):
    return bool(TOKEN) and bool(token) and hmac.compare_digest(token, TOKEN)


def cookie_ok(value):
    return bool(TOKEN) and bool(value) and hmac.compare_digest(value, session_value())


def same_origin(headers):
    """True if Origin (or Referer) names the host the request was sent to."""
    src = headers.get("origin") or headers.get("referer") or ""
    host = headers.get("x-forwarded-host") or headers.get("host") or ""
    return bool(src) and bool(host) and urlparse(src).netloc == host


def decide(method, path, headers, cookies):
    """'allow' | 'login' (browser to login page) | 'deny' (401) | 'csrf' (403)."""
    if not enabled() or path in PUBLIC:
        return "allow"
    if token_ok(headers.get("x-aiops-token", "")):
        return "allow"
    if cookie_ok(cookies.get(COOKIE, "")):
        if method not in ("GET", "HEAD", "OPTIONS") and not same_origin(headers):
            return "csrf"
        return "allow"
    return "login" if method == "GET" and path == "/" else "deny"


def is_https(headers, scheme):
    return headers.get("x-forwarded-proto", scheme) == "https"


LOGIN_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Rancher AI Ops - sign in</title>
<style>
 :root { --bg:#f6f7f9; --panel:#fff; --text:#1b1f24; --muted:#5d6671; --border:#dfe3e8; --accent:#1f6f5c; --on:#fff; --crit:#b42318; }
 @media (prefers-color-scheme: dark) { :root { --bg:#0f1216; --panel:#171b21; --text:#e6e9ed; --muted:#9aa4af;
   --border:#2a313a; --accent:#3fb68f; --on:#0b0e11; --crit:#f97066; } }
 body { margin:0; background:var(--bg); color:var(--text); font:14px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
   display:grid; place-items:center; min-height:100vh; padding:16px; box-sizing:border-box; }
 form { background:var(--panel); border:1px solid var(--border); border-radius:8px; padding:24px; width:100%; max-width:360px; }
 h1 { font-size:18px; margin:0 0 4px; } p { color:var(--muted); margin:0 0 16px; }
 input { width:100%; box-sizing:border-box; padding:8px; border:1px solid var(--border); border-radius:6px;
   background:var(--panel); color:var(--text); font:inherit; margin-bottom:12px; }
 button { width:100%; padding:8px; border:0; border-radius:6px; background:var(--accent); color:var(--on); font:inherit; cursor:pointer; }
 .err { color:var(--crit); margin-bottom:12px; }
</style></head><body>
<form method="post" action="/login"><h1>Rancher AI Ops</h1><p>Enter the dashboard token to continue.</p>
__ERROR__<input type="password" name="token" placeholder="dashboard token" autocomplete="current-password" required autofocus>
<button type="submit">Sign in</button></form></body></html>"""
