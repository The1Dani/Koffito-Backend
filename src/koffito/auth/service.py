"""Accounts and sessions: everything Supabase Auth used to do, done by us.

* Passwords: Argon2id, checked against a policy, never logged or returned.
* Sessions: a 15-minute access JWT (in memory in the app) + a 30-day opaque refresh token in an
  httpOnly cookie. Refresh tokens rotate on every use; replaying an old one revokes the session.
* Email links: single-use random tokens, stored hashed, short expiry.
* No user enumeration: register / forgot-password / resend answer the same way whether or not
  the email exists, and failed logins take the same time for unknown emails.
"""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from ..core.auth import TokenVerifier
from ..core.config import Settings
from ..core.errors import AppError, AuthError, ConflictError, UnprocessableError
from ..db import Database, ServiceAuth
from . import totp
from .mailer import Mail, Mailer
from .opaque import new_token, token_hash
from .passwords import DUMMY_HASH, check_policy, hash_password, needs_rehash, verify_password

logger = logging.getLogger(__name__)

SYSTEM = ServiceAuth()


@dataclass(frozen=True, slots=True)
class Session:
    access_token: str
    expires_in: int
    refresh_token: str
    refresh_expires_at: datetime


@dataclass(frozen=True, slots=True)
class MfaChallenge:
    """Password was right; the account has 2FA, so a TOTP code is needed for a session."""

    mfa_token: str


@dataclass(frozen=True, slots=True)
class TotpSetup:
    secret: str
    otpauth_uri: str


class EmailNotVerified(AppError):
    status_code = 403
    code = "email_not_verified"


class AccountLocked(AppError):
    status_code = 429
    code = "account_locked"


def _invalid_link() -> AppError:
    return AppError(
        "This link has expired or was already used", code="invalid_link", status_code=400
    )


class AuthService:
    def __init__(
        self, db: Database, settings: Settings, verifier: TokenVerifier, mailer: Mailer
    ) -> None:
        self._db = db
        self._settings = settings
        self._verifier = verifier
        self._mailer = mailer

    # --- sign up & email verification ---------------------------------------------------------

    async def register(self, email: str, password: str, first_name: str) -> Mail | None:
        """Create the account (unverified) and return the email to send.

        The confirmation link carries this registration's password hash and name, and confirming
        applies them. So if someone registered the email first (unconfirmed), the mailbox
        owner's own link still gives the account *their* password — no pre-registration
        takeover. An already-confirmed account gets a reset link instead, so the response
        looks the same either way.
        """
        email = normalise_email(email)
        check_policy(password, email=email)
        password_hash, name = hash_password(password), first_name.strip()[:60]
        row = await self._db.fetchrow(
            """
            with u as (
              insert into public.users (email, password_hash) values (%s, %s)
              on conflict (email) do nothing
              returning id
            ), p as (
              insert into public.profiles (id, display_name) select id, %s from u returning id
            ), s as (
              insert into public.user_settings (user_id) select id from p returning user_id
            )
            select id from u
            """,
            [email, password_hash, name],
            auth=SYSTEM,
        )
        if row is not None:
            logger.info("registered user %s", row["id"])
            user_id = UUID(row["id"])
        else:
            existing = await self._user_by_email(email)
            if existing is None:  # deleted in between; nothing to do
                return None
            user_id = UUID(existing["id"])
            if existing["email_verified_at"] is not None:
                token = await self._email_token(
                    user_id, "reset_password", minutes=self._settings.reset_password_ttl_minutes
                )
                return self._mailer.password_reset(email, token)
        # Pending links from other registrations stay valid until one of them is used.
        token = await self._email_token(
            user_id,
            "verify_email",
            minutes=self._settings.verify_email_ttl_hours * 60,
            password_hash=password_hash,
            display_name=name,
            revoke_older=False,
        )
        return self._mailer.verification(email, token)

    async def resend_verification(self, email: str) -> Mail | None:
        """A fresh link for an unconfirmed account. It can't know which pending registration
        is the mailbox owner's, so it confirms the email *and* lets them choose the password
        (a reset link), instead of reusing a password someone else may have typed."""
        user = await self._user_by_email(normalise_email(email))
        if user is None or user["email_verified_at"] is not None:
            return None
        token = await self._email_token(
            UUID(user["id"]), "reset_password", minutes=self._settings.verify_email_ttl_hours * 60
        )
        return self._mailer.confirm_and_choose_password(user["email"], token)

    async def verify_email(self, token: str, *, user_agent: str | None) -> Session:
        """Consume a verification link and sign the user in on this device."""
        row = await self._db.fetchrow(
            """
            with t as (
              update public.email_tokens set used_at = now()
              where token_hash = %s and purpose = 'verify_email'
                and used_at is null and expires_at > now()
              returning user_id, password_hash, display_name
            ), others as (
              -- every other pending link for this account stops working
              update public.email_tokens o set used_at = now()
              from t where o.user_id = t.user_id and o.purpose = 'verify_email'
                and o.used_at is null and o.token_hash <> %s
            ), named as (
              update public.profiles p set display_name = coalesce(t.display_name, p.display_name)
              from t where p.id = t.user_id
            )
            update public.users u
            set email_verified_at = coalesce(u.email_verified_at, now()),
                password_hash = coalesce(t.password_hash, u.password_hash),
                password_changed_at = now()
            from t where u.id = t.user_id
            returning u.id
            """,
            [token_hash(token), token_hash(token)],
            auth=SYSTEM,
        )
        if row is None:
            raise _invalid_link()
        return await self._start_session(UUID(row["id"]), user_agent=user_agent)

    # --- sign in / out --------------------------------------------------------------------------

    async def login(
        self, email: str, password: str, *, user_agent: str | None
    ) -> Session | MfaChallenge:
        user = await self._user_by_email(normalise_email(email))
        if user is None:
            verify_password(DUMMY_HASH, password)  # same cost as a real check
            raise AuthError("Wrong email or password", code="invalid_credentials")

        locked_until = user["locked_until"]
        if locked_until and datetime.fromisoformat(locked_until) > datetime.now(UTC):
            raise AccountLocked(
                "Too many attempts. Try again in a few minutes, or reset your password."
            )

        if not verify_password(user["password_hash"], password):
            await self._record_failure(user["id"])
            raise AuthError("Wrong email or password", code="invalid_credentials")

        # Only after the password is right, so this does not reveal which emails exist.
        if user["email_verified_at"] is None:
            raise EmailNotVerified("Confirm your email first. Check your inbox for the link.")

        new_hash = hash_password(password) if needs_rehash(user["password_hash"]) else None
        await self._db.fetch(
            """
            update public.users
            -- With 2FA the password alone isn't a success: the counter resets after a right
            -- code (verify_mfa), or a known password could reset the lockout between guesses.
            set failed_logins = case when totp_enabled_at is null then 0 else failed_logins end,
                locked_until = case when totp_enabled_at is null then null else locked_until end,
                password_hash = coalesce(%s, password_hash)
            where id = %s
            """,
            [new_hash, user["id"]],
            auth=SYSTEM,
        )
        if user["totp_enabled_at"] is not None:
            return MfaChallenge(self._verifier.issue_challenge(UUID(user["id"])))
        return await self._start_session(UUID(user["id"]), user_agent=user_agent)

    # --- sign in with Google ---------------------------------------------------------------

    async def oauth_sign_in(
        self, provider: str, subject: str, email: str, name: str, *, user_agent: str | None
    ) -> Session | MfaChallenge:
        """Web sign-in with a provider identity: a session, or the 2FA code step."""
        user_id = await self.oauth_link(provider, subject, email, name)
        if await self.has_totp(user_id):
            return MfaChallenge(self._verifier.issue_challenge(user_id))
        return await self._start_session(user_id, user_agent=user_agent)

    async def oauth_link(self, provider: str, subject: str, email: str, name: str) -> UUID:
        """The account for a provider identity the provider says has a verified email.

        Known identity → its account. Otherwise the account with that email is linked (or a new
        one is created). An existing account that never confirmed its email may have a password
        chosen by someone else (pre-registration), so linking wipes that password and its
        pending links and signs it out everywhere — the provider just proved who owns the
        address. Callers still apply 2FA: an enrolled account gets the code step.
        """
        email = normalise_email(email)
        row = await self._db.fetchrow(
            """
            with known as (
              select user_id as id from public.oauth_identities
              where provider = %(provider)s and subject = %(subject)s
            ), created as (
              insert into public.users (email, password_hash, email_verified_at)
              select %(email)s, %(unusable)s, now()
              where not exists (select 1 from known)
              on conflict (email) do nothing
              returning id
            ), p as (
              insert into public.profiles (id, display_name) select id, %(name)s from created
              returning id
            ), s as (
              insert into public.user_settings (user_id) select id from p returning user_id
            )
            select id, true as is_new from created
            union all
            select id, false from known
            """,
            {
                "provider": provider,
                "subject": subject,
                "email": email,
                "name": name.strip()[:60],
                "unusable": hash_password(new_token()),  # nobody knows it; reset sets one
            },
            auth=SYSTEM,
        )
        if row is None:  # an account with this email exists and isn't linked yet
            existing = await self._user_by_email(email)
            if existing is None:
                raise AuthError("Try signing in again", code="oauth_failed")
            row = {"id": existing["id"]}
            if existing["email_verified_at"] is None:
                await self._db.fetch(
                    """
                    with u as (
                      update public.users
                      set password_hash = %s, email_verified_at = now(),
                          password_changed_at = now(), failed_logins = 0, locked_until = null
                      where id = %s returning id
                    ), links as (
                      update public.email_tokens t set used_at = now()
                      from u where t.user_id = u.id and t.used_at is null
                    )
                    update public.refresh_tokens r set revoked_at = now()
                    from u where r.user_id = u.id and r.revoked_at is null
                    """,
                    [hash_password(new_token()), existing["id"]],
                    auth=SYSTEM,
                )
        await self._db.fetch(
            "insert into public.oauth_identities (provider, subject, user_id, email)"
            " values (%s, %s, %s, %s) on conflict (provider, subject) do nothing",
            [provider, subject, row["id"], email],
            auth=SYSTEM,
        )
        return UUID(row["id"])

    # --- two-factor (TOTP) ----------------------------------------------------------------------

    async def verify_mfa(self, mfa_token: str, code: str, *, user_agent: str | None) -> Session:
        """Second step of a sign-in: the challenge from login + a code from the app."""
        user_id = self._verifier.verify_challenge(mfa_token)
        user = await self._totp_user(user_id)
        if user is None or user["totp_enabled_at"] is None:
            raise AuthError("Invalid token", code="invalid_token")
        if user["locked_until"] and datetime.fromisoformat(user["locked_until"]) > datetime.now(
            UTC
        ):
            raise AccountLocked(
                "Too many attempts. Try again in a few minutes, or reset your password."
            )
        if not await self._accept_code(user, code):
            await self._record_failure(user["id"])
            raise AuthError("That code didn't work", code="invalid_mfa_code")
        await self._db.fetch(
            "update public.users set failed_logins = 0, locked_until = null where id = %s",
            [user_id],
            auth=SYSTEM,
        )
        return await self._start_session(user_id, user_agent=user_agent, mfa=True)

    async def setup_totp(self, user_id: UUID) -> TotpSetup:
        """A new (not yet active) secret to scan; it counts once enable_totp() gets a code."""
        user = await self._totp_user(user_id)
        if user is None:
            raise AuthError("Not signed in", code="invalid_token")
        if user["totp_enabled_at"] is not None:
            raise ConflictError("Two-factor sign-in is already on", code="mfa_already_enabled")
        secret = totp.new_secret()
        await self._db.fetch(
            "update public.users set totp_secret = %s, totp_last_step = null"
            " where id = %s and totp_enabled_at is null",
            [totp.encrypt(secret, self._master), user_id],
            auth=SYSTEM,
        )
        return TotpSetup(secret, totp.otpauth_uri(secret, user["email"]))

    async def enable_totp(self, user_id: UUID, code: str, *, user_agent: str | None) -> Session:
        """Turn 2FA on with a first valid code; this device gets a 2FA-verified session."""
        user = await self._totp_user(user_id)
        if user is None or user["totp_secret"] is None:
            raise ConflictError("Start two-factor setup first", code="mfa_not_set_up")
        if user["totp_enabled_at"] is not None:
            raise ConflictError("Two-factor sign-in is already on", code="mfa_already_enabled")
        if not await self._accept_code(user, code):
            raise AuthError("That code didn't work", code="invalid_mfa_code")
        await self._db.fetch(
            "update public.users set totp_enabled_at = now() where id = %s", [user_id], auth=SYSTEM
        )
        return await self._start_session(user_id, user_agent=user_agent, mfa=True)

    async def start_session(self, user_id: UUID, *, user_agent: str | None) -> Session:
        """A new sign-in for an already-authenticated user (mobile Google sign-in exchange)."""
        return await self._start_session(user_id, user_agent=user_agent)

    async def has_totp(self, user_id: UUID) -> bool:
        user = await self._totp_user(user_id)
        return user is not None and user["totp_enabled_at"] is not None

    async def refresh(self, refresh_token: str, *, user_agent: str | None) -> Session:
        """Rotate: the presented token is spent and a new one in the same family is issued.

        Spend, issue and link happen in one statement, so two requests with the same token can
        never both succeed and a crash can't leave the user without a valid token. A token that
        was already spent means a copy exists somewhere: the whole family (that sign-in on every
        device it reached) is revoked. The web app serialises refreshes across tabs (Web
        Locks), so a legitimate client never replays a token.
        """
        token, fresh_id = new_token(), uuid4()
        expires_at = datetime.now(UTC) + timedelta(days=self._settings.refresh_token_ttl_days)
        # The new row's id is chosen up front so the old row is spent *and* linked in a single
        # update (Postgres won't update the same row twice in one statement).
        spent = await self._db.fetchrow(
            """
            with old as (
              update public.refresh_tokens set revoked_at = now(), replaced_by = %s
              where token_hash = %s and revoked_at is null and expires_at > now()
              returning user_id, family_id, mfa
            ), fresh as (
              insert into public.refresh_tokens
                (id, user_id, family_id, token_hash, expires_at, user_agent, mfa)
              select %s, user_id, family_id, %s, %s, %s, mfa from old
            )
            select user_id, mfa from old
            """,
            [
                fresh_id,
                token_hash(refresh_token),
                fresh_id,
                token_hash(token),
                expires_at,
                (user_agent or "")[:200],
            ],
            auth=SYSTEM,
        )
        if spent is None:
            known = await self._db.fetchrow(
                "select user_id, family_id, replaced_by from public.refresh_tokens"
                " where token_hash = %s",
                [token_hash(refresh_token)],
                auth=SYSTEM,
            )
            if known and known["replaced_by"] is not None:
                logger.warning("refresh token reuse for user %s; revoking", known["user_id"])
                await self._revoke_family(known["family_id"])
            raise AuthError("Session expired", code="invalid_refresh")

        access, ttl = self._verifier.issue(UUID(spent["user_id"]), mfa=spent["mfa"])
        return Session(access, ttl, token, expires_at)

    async def logout(self, refresh_token: str | None) -> None:
        if not refresh_token:
            return
        row = await self._db.fetchrow(
            "select family_id from public.refresh_tokens where token_hash = %s",
            [token_hash(refresh_token)],
            auth=SYSTEM,
        )
        if row:
            await self._revoke_family(row["family_id"])

    # --- passwords ------------------------------------------------------------------------------

    async def forgot_password(self, email: str) -> Mail | None:
        user = await self._user_by_email(normalise_email(email))
        if user is None:
            return None
        token = await self._email_token(
            UUID(user["id"]), "reset_password", minutes=self._settings.reset_password_ttl_minutes
        )
        return self._mailer.password_reset(user["email"], token)

    async def reset_password(self, token: str, new_password: str) -> None:
        holder = await self._db.fetchrow(
            """
            select u.email from public.email_tokens t join public.users u on u.id = t.user_id
            where t.token_hash = %s and t.purpose = 'reset_password'
              and t.used_at is null and t.expires_at > now()
            """,
            [token_hash(token)],
            auth=SYSTEM,
        )
        if holder is None:
            raise _invalid_link()
        check_policy(new_password, email=holder["email"])
        row = await self._db.fetchrow(
            """
            with t as (
              update public.email_tokens set used_at = now()
              where token_hash = %s and purpose = 'reset_password'
                and used_at is null and expires_at > now()
              returning user_id
            ), u as (
              update public.users u
              set password_hash = %s, password_changed_at = now(), failed_logins = 0,
                  locked_until = null,
                  -- the reset link proves they own the mailbox
                  email_verified_at = coalesce(u.email_verified_at, now())
              from t where u.id = t.user_id
              returning u.id
            ), signed_out as (
              -- every device is signed out
              update public.refresh_tokens r set revoked_at = now()
              from u where r.user_id = u.id and r.revoked_at is null
            )
            select id from u
            """,
            [token_hash(token), hash_password(new_password)],
            auth=SYSTEM,
        )
        if row is None:  # used or expired in the meantime (e.g. a double submit)
            raise _invalid_link()

    async def change_password(
        self, user_id: UUID, current: str, new: str, *, user_agent: str | None, mfa: bool = False
    ) -> Session:
        user = await self._db.fetchrow(
            "select email, password_hash from public.users where id = %s", [user_id], auth=SYSTEM
        )
        if user is None or not verify_password(user["password_hash"], current):
            raise AuthError("Your current password is not right", code="invalid_credentials")
        if current == new:
            raise UnprocessableError("Pick a password you haven't used here", code="weak_password")
        check_policy(new, email=user["email"])
        await self._db.fetch(
            """
            with u as (
              update public.users set password_hash = %s, password_changed_at = now()
              where id = %s returning id
            )
            update public.refresh_tokens r set revoked_at = now()
            from u where r.user_id = u.id and r.revoked_at is null
            """,
            [hash_password(new), user_id],
            auth=SYSTEM,
        )
        # Every other device is signed out; this one gets a fresh session.
        return await self._start_session(user_id, user_agent=user_agent, mfa=mfa)

    # --- internals ------------------------------------------------------------------------------

    async def _user_by_email(self, email: str) -> dict | None:
        return await self._db.fetchrow(
            """
            select id, email::text as email, password_hash, email_verified_at, locked_until,
                   totp_enabled_at
            from public.users where email = %s
            """,
            [email],
            auth=SYSTEM,
        )

    async def _start_session(
        self, user_id: UUID, *, user_agent: str | None, mfa: bool = False
    ) -> Session:
        """A new sign-in: a new refresh-token family and a first access token."""
        token = new_token()
        expires_at = datetime.now(UTC) + timedelta(days=self._settings.refresh_token_ttl_days)
        await self._db.fetch(
            """
            insert into public.refresh_tokens
              (user_id, family_id, token_hash, expires_at, user_agent, mfa)
            values (%s, %s, %s, %s, %s, %s)
            """,
            [user_id, uuid4(), token_hash(token), expires_at, (user_agent or "")[:200], mfa],
            auth=SYSTEM,
        )
        access, ttl = self._verifier.issue(user_id, mfa=mfa)
        return Session(access, ttl, token, expires_at)

    @property
    def _master(self) -> str:
        return self._settings.auth_jwt_secret.get_secret_value()

    async def _totp_user(self, user_id: UUID) -> dict | None:
        return await self._db.fetchrow(
            """
            select id, email::text as email, locked_until, totp_secret, totp_enabled_at,
                   totp_last_step
            from public.users where id = %s
            """,
            [user_id],
            auth=SYSTEM,
        )

    async def _accept_code(self, user: dict, code: str) -> bool:
        """Check the code and spend its time step in one statement, so it can't be replayed
        (not even by two requests racing each other)."""
        step = totp.matching_step(
            totp.decrypt(user["totp_secret"], self._master), code, after=user["totp_last_step"]
        )
        if step is None:
            return False
        spent = await self._db.fetchrow(
            "update public.users set totp_last_step = %s"
            " where id = %s and coalesce(totp_last_step, -1) < %s returning id",
            [step, user["id"], step],
            auth=SYSTEM,
        )
        return spent is not None

    async def _record_failure(self, user_id: str | UUID) -> None:
        """Wrong password or code: count it; too many in a row lock the account for a while."""
        await self._db.fetch(
            """
            update public.users
            set failed_logins = case when failed_logins + 1 >= %s then 0
                                     else failed_logins + 1 end,
                locked_until = case when failed_logins + 1 >= %s
                                    then now() + make_interval(mins => %s) else locked_until end
            where id = %s
            """,
            [
                self._settings.login_max_failures,
                self._settings.login_max_failures,
                self._settings.login_lockout_minutes,
                user_id,
            ],
            auth=SYSTEM,
        )

    async def _revoke_family(self, family_id: str | UUID) -> None:
        await self._db.fetch(
            "update public.refresh_tokens set revoked_at = now()"
            " where family_id = %s and revoked_at is null",
            [family_id],
            auth=SYSTEM,
        )

    async def _email_token(
        self,
        user_id: UUID,
        purpose: str,
        *,
        minutes: int,
        password_hash: str | None = None,
        display_name: str | None = None,
        revoke_older: bool = True,
    ) -> str:
        """A new single-use link token (stored hashed). By default older unused links for the
        same purpose stop working."""
        token = new_token()
        await self._db.fetch(
            """
            with old as (
              update public.email_tokens set used_at = now()
              where %s and user_id = %s and purpose = %s and used_at is null
            )
            insert into public.email_tokens
              (user_id, purpose, token_hash, expires_at, password_hash, display_name)
            values (%s, %s, %s, now() + make_interval(mins => %s), %s, %s)
            """,
            [
                revoke_older,
                user_id,
                purpose,
                user_id,
                purpose,
                token_hash(token),
                minutes,
                password_hash,
                display_name,
            ],
            auth=SYSTEM,
        )
        return token


def normalise_email(email: str) -> str:
    return email.strip().lower()
