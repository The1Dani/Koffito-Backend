"""Two-factor sign-in (TOTP) and the admin gate that requires it."""

import time

from koffito.auth import totp
from tests.conftest import enroll_mfa, signup, sql

PASSWORD = "Cortado-and-croissant"


def now_code(secret: str, offset: int = 0) -> str:
    return totp.code_at(secret, int(time.time() // totp.STEP) + offset)


def test_admin_routes_need_a_2fa_session(client, outbox, clean_db):
    admin = signup(client, outbox, "admin@example.com")
    sql(clean_db, "update profiles set is_admin = true")
    r = client.get("/admin/venues", headers=admin)
    assert r.status_code == 403 and r.json()["error"]["code"] == "mfa_setup_required"

    verified, secret = enroll_mfa(client, admin)
    assert client.get("/admin/venues", headers=verified).status_code == 200
    # The pre-2FA token is still a valid session, but not good enough for admin.
    r = client.get("/admin/venues", headers=admin)
    assert r.status_code == 403 and r.json()["error"]["code"] == "mfa_required"
    # The secret is stored encrypted.
    ((stored,),) = sql(clean_db, "select totp_secret from users")
    assert secret not in stored


def test_login_with_2fa_takes_a_code_and_refresh_keeps_it(client, outbox, clean_db):
    user = signup(client, outbox, "admin@example.com")
    sql(clean_db, "update profiles set is_admin = true")
    _, secret = enroll_mfa(client, user)
    client.cookies.clear()

    r = client.post("/auth/login", json={"email": "admin@example.com", "password": PASSWORD})
    assert r.status_code == 200 and r.json()["mfa_required"] is True
    assert "access_token" not in r.json() and "koffito_refresh" not in r.cookies
    challenge = r.json()["mfa_token"]
    # The challenge is not an access token.
    assert client.get("/me", headers={"Authorization": f"Bearer {challenge}"}).status_code == 401

    bad = client.post("/auth/mfa/verify", json={"mfa_token": challenge, "code": "000000"})
    assert bad.status_code == 401 and bad.json()["error"]["code"] == "invalid_mfa_code"

    code = now_code(secret, 1)  # the setup code used the current step; this is a fresh one
    r = client.post("/auth/mfa/verify", json={"mfa_token": challenge, "code": code})
    assert r.status_code == 200, r.text
    cookie = r.cookies.get("koffito_refresh")
    # The same code can't be used twice.
    again = client.post("/auth/mfa/verify", json={"mfa_token": challenge, "code": code})
    assert again.status_code == 401

    refreshed = client.post("/auth/refresh", cookies={"koffito_refresh": cookie})
    assert refreshed.status_code == 200
    headers = {"Authorization": f"Bearer {refreshed.json()['access_token']}"}
    assert client.get("/admin/venues", headers=headers).status_code == 200


def test_logging_in_again_does_not_reset_the_code_lockout(client, outbox, settings):
    user = signup(client, outbox, "ana@example.com")
    enroll_mfa(client, user)
    login = {"email": "ana@example.com", "password": PASSWORD}
    challenge = client.post("/auth/login", json=login).json()["mfa_token"]
    for _ in range(settings.login_max_failures - 1):
        client.post("/auth/mfa/verify", json={"mfa_token": challenge, "code": "000000"})
    challenge = client.post("/auth/login", json=login).json()["mfa_token"]
    client.post("/auth/mfa/verify", json={"mfa_token": challenge, "code": "000000"})
    r = client.post("/auth/login", json=login)
    assert r.status_code == 429 and r.json()["error"]["code"] == "account_locked"


def test_2fa_cannot_be_set_up_twice(client, outbox):
    user = signup(client, outbox, "ana@example.com")
    verified, _ = enroll_mfa(client, user)
    r = client.post("/auth/mfa/setup", headers=verified)
    assert r.status_code == 409 and r.json()["error"]["code"] == "mfa_already_enabled"
