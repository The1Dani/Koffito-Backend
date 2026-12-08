"""`/auth/oauth/*`: Sign in with Google (only when GOOGLE_CLIENT_ID/SECRET are set).

`start` sends the browser to Google; Google sends it back to `callback`, which signs the user
in by setting the usual refresh cookie and redirecting to the app's /oauth-callback page (the
app then calls /auth/refresh). No token ever appears in a URL, except for accounts with 2FA:
those land on /login with a short-lived challenge in the URL *fragment* (never sent to a
server), which is useless without a code from their authenticator app.

The mobile app starts with `?code_challenge=<S256 of a secret it keeps>` in an in-app browser.
The callback then returns to `{NATIVE_APP_SCHEME}://oauth-callback?code=…`: a 60-second code
that only works together with that secret (`POST /auth/oauth/exchange`), so an app that
intercepts the redirect can't use it.
"""

import base64
import hashlib
import hmac
import logging
import re
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from ...auth import oauth
from ...auth.service import AuthService, MfaChallenge
from ...core.auth import TokenVerifier
from ...core.errors import AppError, AuthError, NotFoundError
from ..deps import get_auth_service
from .auth import AUTH, SessionOut, _set_cookie, _user_agent

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth/oauth", tags=["auth"])

FLOW_COOKIE = "koffito_oauth"
FLOW_TTL_SECONDS = 600


_CHALLENGE = re.compile(r"^[A-Za-z0-9_-]{43,128}$")


class ProvidersOut(BaseModel):
    providers: list[str]


class ExchangeIn(BaseModel):
    code: str = Field(min_length=20, max_length=2000)
    code_verifier: str = Field(min_length=43, max_length=128)


def _s256(verifier: str) -> str:
    return (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    )


@router.get("/providers", response_model=ProvidersOut)
async def providers(request: Request):
    """Which "Sign in with …" buttons the app should show."""
    return ProvidersOut(providers=["google"] if request.app.state.settings.google_enabled else [])


@router.get("/google/start", dependencies=[Depends(AUTH)])
async def google_start(request: Request, code_challenge: str | None = Query(default=None)):
    """Web: plain navigation. Mobile: add `code_challenge` (S256, base64url) of an app secret."""
    settings = request.app.state.settings
    if not settings.google_enabled:
        raise NotFoundError("Google sign-in is not set up", code="oauth_disabled")
    if code_challenge is not None and not _CHALLENGE.match(code_challenge):
        raise AppError("Bad code_challenge", code="validation_error", status_code=422)
    state, verifier = oauth.new_flow()
    response = RedirectResponse(oauth.authorize_url(settings, state, verifier), status_code=302)
    # Lax, not Strict: it has to come back on Google's cross-site redirect to the callback.
    response.set_cookie(
        FLOW_COOKIE,
        f"{state}.{verifier}.{code_challenge or ''}",
        max_age=FLOW_TTL_SECONDS,
        path=f"{settings.auth_cookie_path}/oauth",
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
    )
    return response


@router.get("/google/callback", dependencies=[Depends(AUTH)])
async def google_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    service: AuthService = Depends(get_auth_service),
):
    settings = request.app.state.settings
    app_url = settings.app_base_url
    expected_state, _, rest = request.cookies.get(FLOW_COOKIE, "").partition(".")
    verifier, _, app_challenge = rest.partition(".")
    native = f"{settings.native_app_scheme}://oauth-callback"

    def back_to_login(error: str) -> RedirectResponse:
        target = (
            f"{native}?error={quote(error)}"
            if app_challenge
            else f"{app_url}/login?oauth_error={quote(error)}"
        )
        return finish(RedirectResponse(target, 302))

    def finish(response: RedirectResponse) -> RedirectResponse:
        response.delete_cookie(
            FLOW_COOKIE,
            path=f"{settings.auth_cookie_path}/oauth",
            httponly=True,
            secure=settings.cookie_secure,
            samesite="lax",
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    if not settings.google_enabled:
        return back_to_login("oauth_disabled")
    # The state ties this callback to the browser that started it (no login CSRF).
    if not (code and state and expected_state and verifier) or not hmac.compare_digest(
        state, expected_state
    ):
        return back_to_login("oauth_state")
    try:
        google = await oauth.exchange_code(settings, code, verifier)
        if app_challenge:
            user_id = await service.oauth_link("google", google.subject, google.email, google.name)
        else:
            result = await service.oauth_sign_in(
                "google", google.subject, google.email, google.name, user_agent=_user_agent(request)
            )
    except AppError as exc:
        logger.info("google sign-in failed: %s", exc.code)
        return back_to_login(exc.code)
    if app_challenge:
        tokens: TokenVerifier = request.app.state.verifier
        if await service.has_totp(user_id):
            target = f"{native}?mfa_token={tokens.issue_challenge(user_id)}"
        else:  # the session itself is made at /exchange, by the app holding the verifier
            target = f"{native}?code={tokens.issue_exchange(user_id, app_challenge)}"
        return finish(RedirectResponse(target, 302))
    if isinstance(result, MfaChallenge):
        return finish(RedirectResponse(f"{app_url}/login#mfa_token={result.mfa_token}", 302))
    response = RedirectResponse(f"{app_url}/oauth-callback", 302)
    _set_cookie(request, response, result)
    return finish(response)


@router.post("/exchange", response_model=SessionOut, dependencies=[Depends(AUTH)])
async def exchange(
    body: ExchangeIn,
    request: Request,
    response: Response,
    service: AuthService = Depends(get_auth_service),
):
    """Mobile: trade the code from `{scheme}://oauth-callback?code=…` + the PKCE verifier for a
    session (refresh token in the body, as for every native session)."""
    verifier: TokenVerifier = request.app.state.verifier
    user = verifier.verify(body.code, typ="oauth_exchange")
    if not hmac.compare_digest(_s256(body.code_verifier), str(user.claims.get("chl", ""))):
        raise AuthError("Invalid token", code="invalid_token")
    session = await service.start_session(user.id, user_agent=_user_agent(request))
    return _set_cookie(request, response, session)
