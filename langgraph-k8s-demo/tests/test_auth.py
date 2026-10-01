"""Dashboard/API authentication (app/auth.py) through the real FastAPI app, without its DB lifespan."""
import os

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql://unused@localhost/unused")
from fastapi.testclient import TestClient  # noqa: E402

from app import auth, server  # noqa: E402

TOKEN = "t0ken-for-tests"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(auth, "TOKEN", TOKEN)
    return TestClient(server.app, base_url="https://aiops.hb.lab", follow_redirects=False)


def test_health_is_public(client):
    assert client.get("/healthz").status_code == 200


@pytest.mark.parametrize("method,path", [("GET", "/api/status"), ("GET", "/api/incidents"),
                                         ("POST", "/chat"), ("POST", "/resume"), ("GET", "/threads/x"),
                                         ("POST", "/api/sweep")])
def test_everything_else_needs_auth(client, method, path):
    assert client.request(method, path, json={}).status_code == 401


def test_browser_is_sent_to_login(client):
    r = client.get("/")
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert "dashboard token" in client.get("/login").text


def test_wrong_token_is_refused(client):
    r = client.post("/login", data={"token": "nope"})
    assert r.status_code == 401 and "Wrong token" in r.text and auth.COOKIE not in r.cookies


def test_login_sets_hardened_cookie_and_opens_dashboard(client):
    r = client.post("/login", data={"token": TOKEN})
    assert r.status_code == 303 and r.headers["location"] == "/"
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "secure" in cookie
    assert TOKEN not in r.headers["set-cookie"], "the cookie must not contain the token itself"
    assert client.get("/").status_code == 200


def test_cookie_post_requires_same_origin(client):
    client.post("/login", data={"token": TOKEN})
    assert client.post("/logout").status_code == 403, "no Origin -> refused (CSRF guard)"
    assert client.post("/logout", headers={"origin": "https://evil.example"}).status_code == 403
    assert client.post("/logout", headers={"origin": "https://aiops.hb.lab"}).status_code == 200


def test_api_token_header_works(client):
    assert client.get("/", headers={"X-AIOps-Token": TOKEN}).status_code == 200
    assert client.get("/", headers={"X-AIOps-Token": "wrong"}).status_code == 303


def test_no_token_configured_means_open_demo_agent(monkeypatch):
    monkeypatch.setattr(auth, "TOKEN", "")
    c = TestClient(server.app, follow_redirects=False)
    assert c.get("/").status_code == 200
    assert c.post("/api/sweep").status_code == 401, "pilot write endpoints still refuse without a token"
