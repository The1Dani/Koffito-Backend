"""Google sign-in: authorization-code flow with PKCE, done by the backend.

The browser never handles Google's tokens: Google redirects to our callback with a one-time
code, we exchange it server-to-server (with our client secret and the PKCE verifier) and read
the ID token from that response. Per OpenID Connect Core 3.1.3.7 an ID token received directly
from the token endpoint over TLS may be trusted without checking its signature; issuer,
audience, expiry and email_verified are still checked here.
"""

import base64
import hashlib
import json
import secrets
import time
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx

from ..core.config import Settings
from ..core.errors import AppError

AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
ISSUERS = {"accounts.google.com", "https://accounts.google.com"}

# Tests swap in an httpx.MockTransport.
TRANSPORT: httpx.AsyncBaseTransport | None = None


class OAuthFailed(AppError):
    status_code = 400
    code = "oauth_failed"


@dataclass(frozen=True, slots=True)
class GoogleUser:
    subject: str
    email: str
    name: str


def new_flow() -> tuple[str, str]:
    """(state, PKCE verifier) for one sign-in attempt."""
    return secrets.token_urlsafe(24), secrets.token_urlsafe(48)


def authorize_url(settings: Settings, state: str, verifier: str) -> str:
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    return f"{AUTHORIZE_URL}?" + urlencode(
        {
            "client_id": settings.google_client_id,
            "redirect_uri": settings.google_redirect_uri,
            "response_type": "code",
            "scope": "openid email profile",
            "state": state,
            "code_challenge": challenge.decode(),
            "code_challenge_method": "S256",
            "prompt": "select_account",
        }
    )


async def exchange_code(settings: Settings, code: str, verifier: str) -> GoogleUser:
    assert settings.google_client_secret is not None
    try:
        async with httpx.AsyncClient(transport=TRANSPORT, timeout=10) as client:
            response = await client.post(
                TOKEN_URL,
                data={
                    "client_id": settings.google_client_id,
                    "client_secret": settings.google_client_secret.get_secret_value(),
                    "code": code,
                    "code_verifier": verifier,
                    "redirect_uri": settings.google_redirect_uri,
                    "grant_type": "authorization_code",
                },
            )
    except httpx.HTTPError as exc:
        raise OAuthFailed("Couldn't reach Google") from exc
    if response.status_code != 200:
        raise OAuthFailed("Google rejected the sign-in")
    id_token = response.json().get("id_token")
    if not isinstance(id_token, str):
        raise OAuthFailed("Google sent no identity")
    return read_id_token(id_token, client_id=settings.google_client_id or "")


def read_id_token(id_token: str, *, client_id: str, now: float | None = None) -> GoogleUser:
    try:
        payload = id_token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError) as exc:
        raise OAuthFailed("Google sent an unreadable identity") from exc
    aud = claims.get("aud")
    if (
        claims.get("iss") not in ISSUERS
        or (aud != client_id and not (isinstance(aud, list) and client_id in aud))
        or not isinstance(claims.get("exp"), int | float)
        or claims["exp"] < (now if now is not None else time.time())
        or not isinstance(claims.get("sub"), str)
        or not claims["sub"]
    ):
        raise OAuthFailed("Google sent an identity that isn't for us")
    if claims.get("email_verified") is not True or not isinstance(claims.get("email"), str):
        raise OAuthFailed("Your Google email isn't verified", code="oauth_email_unverified")
    name = claims.get("given_name") or claims.get("name") or claims["email"].split("@")[0]
    return GoogleUser(claims["sub"], claims["email"], str(name)[:60])
