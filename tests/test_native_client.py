"""The mobile app: refresh token in the body instead of a cookie, and Google sign-in by code."""

import base64
import hashlib
import secrets
from urllib.parse import parse_qs, urlparse

from tests.conftest import enroll_mfa, signup
from tests.test_oauth import google  # noqa: F401  (fixture)

NATIVE = {"X-Koffito-Client": "native"}
PASSWORD = "Cortado-and-croissant"


def native_login(client, email="ana@example.com"):
    r = client.post("/auth/login", headers=NATIVE, json={"email": email, "password": PASSWORD})
    assert r.status_code == 200, r.text
    client.cookies.clear()  # the app has no cookie jar to lean on
    return r.json()


def test_native_gets_the_refresh_token_in_the_body_and_web_does_not(client, outbox):
    signup(client, outbox, "ana@example.com")
    web = client.post("/auth/login", json={"email": "ana@example.com", "password": PASSWORD})
    assert web.json()["refresh_token"] is None
    assert native_login(client)["refresh_token"]


def test_native_refresh_rotates_and_logout_revokes(client, outbox):
    signup(client, outbox, "ana@example.com")
    first = native_login(client)["refresh_token"]
    r = client.post("/auth/refresh", headers=NATIVE, json={"refresh_token": first})
    assert r.status_code == 200
    second = r.json()["refresh_token"]
    assert second and second != first
    client.cookies.clear()
    # A replayed token ends the session, same as the cookie flow.
    assert (
        client.post("/auth/refresh", headers=NATIVE, json={"refresh_token": first}).status_code
        == 401
    )
    third = native_login(client)["refresh_token"]
    assert (
        client.post("/auth/logout", headers=NATIVE, json={"refresh_token": third}).status_code
        == 204
    )
    assert (
        client.post("/auth/refresh", headers=NATIVE, json={"refresh_token": third}).status_code
        == 401
    )


def test_native_refresh_and_logout_need_only_the_native_header(client, outbox):
    """The app sends `X-Koffito-Client: native`, not the web's CSRF header (the shared test
    client adds that one by default, which hid this)."""
    signup(client, outbox, "ana@example.com")
    token = native_login(client)["refresh_token"]
    del client.headers["X-Requested-With"]
    r = client.post("/auth/refresh", headers=NATIVE, json={"refresh_token": token})
    assert r.status_code == 200, r.text
    fresh = r.json()["refresh_token"]
    r = client.post("/auth/logout", headers=NATIVE, json={"refresh_token": fresh})
    assert r.status_code == 204, r.text
    assert (
        client.post("/auth/refresh", headers=NATIVE, json={"refresh_token": fresh}).status_code
        == 401
    )


def test_cookie_refresh_without_any_client_header_is_refused(client, outbox):
    signup(client, outbox, "ana@example.com")
    client.post("/auth/login", json={"email": "ana@example.com", "password": PASSWORD})
    del client.headers["X-Requested-With"]
    r = client.post("/auth/refresh")
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "csrf_header_missing"


def test_body_token_is_ignored_without_the_native_header(client, outbox):
    signup(client, outbox, "ana@example.com")
    token = native_login(client)["refresh_token"]
    assert client.post("/auth/refresh", json={"refresh_token": token}).status_code == 401


def pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    return verifier, challenge.decode()


def native_google(google, challenge):  # noqa: F811
    client = google["client"]
    start = client.get("/auth/oauth/google/start", params={"code_challenge": challenge})
    assert start.status_code == 302
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    return client.get(
        "/auth/oauth/google/callback",
        params={"code": "one-time", "state": state},
        cookies={"koffito_oauth": start.cookies.get("koffito_oauth")},
    )


def test_native_google_returns_a_code_only_the_app_can_use(google, clean_db):  # noqa: F811
    verifier, challenge = pkce()
    r = native_google(google, challenge)
    location = r.headers["location"]
    assert location.startswith("koffito://oauth-callback?code=")
    assert not r.cookies.get("koffito_refresh")
    code = parse_qs(urlparse(location).query)["code"][0]
    client = google["client"]
    wrong = client.post(
        "/auth/oauth/exchange", headers=NATIVE, json={"code": code, "code_verifier": pkce()[0]}
    )
    assert wrong.status_code == 401
    ok = client.post(
        "/auth/oauth/exchange", headers=NATIVE, json={"code": code, "code_verifier": verifier}
    )
    assert ok.status_code == 200 and ok.json()["refresh_token"]


def test_native_google_with_2fa_returns_a_challenge(google, outbox, clean_db):  # noqa: F811
    client = google["client"]
    enroll_mfa(client, signup(client, outbox, "ana@example.com"))
    location = native_google(google, pkce()[1]).headers["location"]
    assert location.startswith("koffito://oauth-callback?mfa_token=")


def test_native_google_errors_go_back_to_the_app(google, clean_db):  # noqa: F811
    google["claims"] = {"email_verified": False}
    location = native_google(google, pkce()[1]).headers["location"]
    assert location == "koffito://oauth-callback?error=oauth_email_unverified"


def test_bad_challenge_is_refused(google):  # noqa: F811
    assert (
        google["client"]
        .get("/auth/oauth/google/start", params={"code_challenge": "x.y"})
        .status_code
        == 422
    )
