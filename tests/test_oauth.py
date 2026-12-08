"""Sign in with Google, with Google's token endpoint mocked."""

import base64
import json
import time
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from koffito.auth import oauth
from koffito.main import create_app
from tests.conftest import enroll_mfa, make_client, make_settings, signup, sql

CLIENT_ID = "client-123.apps.googleusercontent.com"


def id_token(**claims) -> str:
    body = {
        "iss": "https://accounts.google.com",
        "aud": CLIENT_ID,
        "exp": int(time.time()) + 300,
        "sub": "google-sub-1",
        "email": "ana@example.com",
        "email_verified": True,
        "given_name": "Ana",
        **claims,
    }
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()  # noqa: E731
    return f"{enc({'alg': 'RS256'})}.{enc(body)}.sig"


@pytest.fixture
def google(clean_db, outbox, monkeypatch):
    """A client with Google sign-in on; set `google.claims` before calling `sign_in`."""
    app = create_app(make_settings(google_client_id=CLIENT_ID, google_client_secret="s3cret"))
    seen: dict = {}

    def token_endpoint(request: httpx.Request) -> httpx.Response:
        seen.update(parse_qs(request.content.decode()))
        return httpx.Response(200, json={"id_token": id_token(**google_state["claims"])})

    google_state = {"claims": {}}
    monkeypatch.setattr(oauth, "TRANSPORT", httpx.MockTransport(token_endpoint))
    with make_client(app) as client:
        app.state.mailer.send = outbox.send
        client.follow_redirects = False

        def sign_in(state_override: str | None = None) -> httpx.Response:
            start = client.get("/auth/oauth/google/start")
            assert start.status_code == 302
            state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
            flow = start.cookies.get("koffito_oauth")
            return client.get(
                "/auth/oauth/google/callback",
                params={"code": "one-time", "state": state_override or state},
                cookies={"koffito_oauth": flow},
            )

        google_state["client"] = client
        google_state["sign_in"] = sign_in
        google_state["seen"] = seen
        yield google_state


def test_providers_reflect_config(client):
    assert client.get("/auth/oauth/providers").json() == {"providers": []}
    assert client.get("/auth/oauth/google/start").status_code == 404


def test_new_user_gets_an_account_and_a_session(google, clean_db):
    r = google["sign_in"]()
    assert r.status_code == 302 and r.headers["location"] == "http://app.test/oauth-callback"
    assert r.cookies.get("koffito_refresh")
    assert google["seen"]["code_verifier"] and google["seen"]["client_secret"] == ["s3cret"]
    assert sql(clean_db, "select email::text, email_verified_at is not null from users") == [
        ("ana@example.com", True)
    ]
    assert sql(clean_db, "select display_name from profiles") == [("Ana",)]
    # Second time: same account, no duplicate.
    assert google["sign_in"]().headers["location"].endswith("/oauth-callback")
    assert sql(clean_db, "select count(*) from users") == [(1,)]


def test_state_mismatch_is_refused(google, clean_db):
    r = google["sign_in"](state_override="forged")
    assert r.headers["location"] == "http://app.test/login?oauth_error=oauth_state"
    assert sql(clean_db, "select count(*) from users") == [(0,)]


def test_unverified_google_email_is_refused(google, clean_db):
    google["claims"] = {"email_verified": False}
    r = google["sign_in"]()
    assert "oauth_error=oauth_email_unverified" in r.headers["location"]
    assert sql(clean_db, "select count(*) from users") == [(0,)]


def test_token_for_another_app_is_refused(google, clean_db):
    google["claims"] = {"aud": "someone-else"}
    assert "oauth_error=oauth_failed" in google["sign_in"]().headers["location"]


def test_pre_registered_unconfirmed_account_loses_the_attackers_password(google, clean_db):
    client = google["client"]
    # An attacker registers the victim's email and never confirms it.
    client.post(
        "/auth/register",
        json={"email": "ana@example.com", "password": "Attacker-pass-123", "first_name": "X"},
    )
    google["sign_in"]()
    r = client.post(
        "/auth/login", json={"email": "ana@example.com", "password": "Attacker-pass-123"}
    )
    assert r.status_code == 401
    assert sql(clean_db, "select count(*) from email_tokens where used_at is null") == [(0,)]


def test_accounts_with_2fa_still_need_the_code(google, outbox, clean_db):
    client = google["client"]
    headers = signup(client, outbox, "ana@example.com")
    enroll_mfa(client, headers)
    r = google["sign_in"]()
    assert r.headers["location"].startswith("http://app.test/login#mfa_token=")
    assert not r.cookies.get("koffito_refresh")
