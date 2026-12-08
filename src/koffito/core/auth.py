"""Access tokens: issued by us (src/koffito/auth), verified here on every request.

Access tokens are short-lived JWTs signed with HS256 using `AUTH_JWT_SECRET`, a key only this
server knows. They carry no permissions: `sub` (the user id) is the identity the API acts on,
and admin rights and data visibility are decided by the database for that user. The one
other claim used is `mfa`, a fact about how the session was signed in (with the
authenticator-app code step); admin routes require it on top of the database's admin flag.
"""

import secrets
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import jwt
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .errors import AuthError

ALGORITHM = "HS256"
CHALLENGE_TTL_SECONDS = 300  # time to type the authenticator code after the password
EXCHANGE_TTL_SECONDS = 60  # mobile Google sign-in: one-time code → session


@dataclass(frozen=True, slots=True)
class AuthenticatedUser:
    """The verified caller. `id` is the token's `sub`."""

    id: UUID
    claims: Mapping[str, Any] = field(repr=False)


class TokenVerifier:
    """Issues and verifies our access tokens: signature, expiry, issuer, audience, type."""

    def __init__(
        self,
        secret: str,
        *,
        issuer: str,
        audience: str,
        ttl_seconds: int,
        leeway: int = 10,
    ) -> None:
        self._secret = secret
        self._issuer = issuer
        self._audience = audience
        self._ttl = ttl_seconds
        self._leeway = leeway

    def issue(
        self, user_id: UUID, *, now: float | None = None, mfa: bool = False
    ) -> tuple[str, int]:
        """A new access token for `user_id` and its lifetime in seconds."""
        return self._encode(user_id, "access", self._ttl, now=now, mfa=mfa), self._ttl

    def issue_challenge(self, user_id: UUID, *, now: float | None = None) -> str:
        """Proof that the password was right, exchanged with a TOTP code for a session.
        Its `typ` is not `access`, so it opens no API route by itself."""
        return self._encode(user_id, "mfa_challenge", CHALLENGE_TTL_SECONDS, now=now)

    def verify_challenge(self, token: str) -> UUID:
        return self.verify(token, typ="mfa_challenge").id

    def issue_exchange(self, user_id: UUID, code_challenge: str) -> str:
        """Mobile Google sign-in: a 60-second code the app trades for a session. It is bound
        to the app's PKCE challenge, so only the app that started the sign-in can use it."""
        return self._encode(
            user_id, "oauth_exchange", EXCHANGE_TTL_SECONDS, now=None, extra={"chl": code_challenge}
        )

    def _encode(
        self,
        user_id: UUID,
        typ: str,
        ttl: int,
        *,
        now: float | None,
        mfa: bool = False,
        extra: dict[str, str] | None = None,
    ) -> str:
        issued_at = int(now if now is not None else time.time())
        claims = {
            "sub": str(user_id),
            "iss": self._issuer,
            "aud": self._audience,
            "iat": issued_at,
            "exp": issued_at + ttl,
            "jti": secrets.token_urlsafe(12),
            "typ": typ,
        }
        if mfa:
            claims["mfa"] = True
        claims.update(extra or {})
        return jwt.encode(claims, self._secret, algorithm=ALGORITHM)

    def verify(self, token: str, *, typ: str = "access") -> AuthenticatedUser:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise AuthError("Invalid token", code="invalid_token") from exc
        # Pin the algorithm: never let the token choose (e.g. `none` or a public-key alg).
        if header.get("alg") != ALGORITHM:
            raise AuthError("Invalid token", code="invalid_token")
        try:
            claims = jwt.decode(
                token,
                self._secret,
                algorithms=[ALGORITHM],
                audience=self._audience,
                issuer=self._issuer,
                leeway=self._leeway,
                options={"require": ["exp", "iat", "sub", "iss", "aud"]},
            )
        except jwt.ExpiredSignatureError as exc:
            raise AuthError("Token expired", code="token_expired") from exc
        except jwt.PyJWTError as exc:
            raise AuthError("Invalid token", code="invalid_token") from exc
        if claims.get("typ") != typ:
            raise AuthError("Invalid token", code="invalid_token")
        try:
            user_id = UUID(str(claims["sub"]))
        except ValueError as exc:
            raise AuthError("Invalid token", code="invalid_token") from exc
        return AuthenticatedUser(id=user_id, claims=claims)


_bearer = HTTPBearer(auto_error=False)


async def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> AuthenticatedUser:
    """FastAPI dependency: the verified user behind `Authorization: Bearer <token>`.

    The user id only ever comes from here — never from a request body or query string.
    """
    if credentials is None or not credentials.credentials:
        raise AuthError("Missing bearer token", code="missing_token")
    verifier: TokenVerifier = request.app.state.verifier
    user = verifier.verify(credentials.credentials)
    request.state.user = user
    return user
