# Security

Koffito implements its own authentication and authorization; no third-party identity or data
service is involved. This page describes every mechanism and where it lives in the code.

## Overview

```
Browser (koffito-web)                         FastAPI (this repo)                    Postgres
────────────────────                          ───────────────────                    ────────
access token: in memory only   ──Bearer──▶   core/auth.py  verify HS256 JWT  ──▶  app.user_id set per
refresh token: httpOnly cookie ──cookie──▶   auth/service.py rotate / revoke        transaction; SQL
                                                                                    functions check it
```

## Accounts and passwords — `src/koffito/auth/passwords.py`

- Passwords are hashed with **Argon2id** (OWASP baseline: 19 MiB memory, 2 iterations,
  1 lane), each with its own random salt. Only the PHC hash string is stored
  (`users.password_hash`); the password is never logged or returned.
- **Policy**: 8–128 characters, not one of the ~2 000 most common passwords of 8+ characters
  (SecLists, `auth/common_passwords.txt`), not the email's local part.
- Hashes are upgraded transparently on the next login if the parameters change.
- Emails are case-insensitive (`citext`) and unique.

## Sessions — `src/koffito/core/auth.py`, `src/koffito/auth/service.py`

| | Access token | Refresh token |
| --- | --- | --- |
| Format | JWT, HS256, signed with `AUTH_JWT_SECRET` (≥ 32 chars) | 256-bit random string |
| Lifetime | 15 minutes | 30 days |
| Where the client keeps it | JavaScript memory only | `httpOnly`, `SameSite=Strict`, `Secure` (HTTPS) cookie, path `/api/auth` |
| Stored on the server | not stored | SHA-256 hash only (`refresh_tokens`) |

- Access-token checks: algorithm pinned to HS256 (`alg: none` and algorithm switching are
  refused), signature, `exp` (10 s leeway), `iss`, `aud`, `typ=access`, `sub` is a UUID. The
  token carries **no permissions**: the user id is the identity; the only other claim acted on
  is `mfa: true`, meaning this sign-in passed the authenticator-code step (it is copied to every
  refreshed token through `refresh_tokens.mfa`).
- **Rotation**: every `/auth/refresh` spends the presented refresh token (one conditional
  `UPDATE`, so two concurrent requests can't both succeed) and issues a new one in the same
  *family*.
- **Reuse detection**: if an already-spent refresh token is presented again, someone holds a
  copy, so the whole family (that sign-in on every device) is revoked.
- The web client serialises refreshes across browser tabs with the Web Locks API, so a
  legitimate client never replays a token.
- **CSRF**: the cookie is `SameSite=Strict` and the cookie-based routes (`/auth/refresh`,
  `/auth/logout`) also require the header `X-Requested-With: koffito`, which a cross-site form
  or image cannot send.
- **Native apps** (`X-Koffito-Client: native`) get the refresh token in the JSON body and send
  it back in the body of `/auth/refresh` and `/auth/logout`; the app keeps it in the OS
  keychain/keystore. CSRF does not apply (no cookie), and rotation and reuse detection are the
  same rows and code paths as for the cookie.
- Logout revokes the family. Password change and password reset revoke **all** of the user's
  refresh tokens.

## Two-factor sign-in (TOTP) — `src/koffito/auth/totp.py`

- Authenticator-app codes (RFC 6238: SHA-1, 30 s, 6 digits, ±1 step for clock drift), stdlib
  `hmac` with a constant-time compare; tested against the RFC vectors.
- Setup: `POST /auth/mfa/setup` stores a new secret, **encrypted** (AES-GCM, key derived from
  `AUTH_JWT_SECRET`); it only counts after `POST /auth/mfa/enable` gets a valid code.
- Login of an enrolled account returns a 5-minute challenge (`typ=mfa_challenge`, useless as an
  access token) instead of a session; `POST /auth/mfa/verify` exchanges it plus a code.
- A code's time step is spent in the same `UPDATE` that accepts it (`totp_last_step`), so a code
  can't be replayed, even by two racing requests. Wrong codes count toward the login lockout.
- **Admin routes require it**: `require_admin` needs the database's admin flag *and* an
  `mfa` session; otherwise `403 mfa_setup_required` (not enrolled) or `403 mfa_required`.
- Lost phone: `python -m koffito.cli reset-2fa <email>` (also signs that account out).

## Sign in with Google — `src/koffito/auth/oauth.py`, `api/routes/oauth.py`

- Off unless `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` are set. Redirect URI to register:
  `{APP_BASE_URL}{AUTH_COOKIE_PATH}/oauth/google/callback`.
- Authorization-code flow with PKCE (S256). `state` + verifier live in an `httpOnly`,
  `SameSite=Lax` cookie (Lax so it survives Google's redirect back); a mismatched state is
  refused (no login CSRF).
- The code is exchanged server-to-server; the ID token comes straight from Google's token
  endpoint over TLS (OIDC Core 3.1.3.7), and `iss`, `aud`, `exp` and `email_verified` are
  checked. Unverified Google emails are refused.
- Identities are keyed on Google's `sub` (`oauth_identities`), not the email. Linking to an
  existing account whose email was never confirmed **wipes its password, its pending links and
  its sessions** first (closing the pre-registration takeover, same idea as migration 002).
- Success sets the normal refresh cookie and redirects to `/oauth-callback`; no token is ever
  in a URL. Accounts with 2FA still get the code step (the challenge goes in the URL fragment,
  which browsers never send to a server).
- **Native apps** cannot receive a cookie from the system browser, so the callback redirects to
  `koffito://oauth-callback?code=…`. The code is a 60-second JWT (`typ=oauth_exchange`) that is
  bound to the app's PKCE challenge (`chl` claim): another app that registers the same URL
  scheme and steals the code still cannot swap it at `POST /auth/oauth/exchange` without the
  verifier, which never leaves the app. A 2FA account gets `?mfa_token=…` instead, which is
  useless without the authenticator code.

## Email verification and password reset

- **No pre-registration takeover.** Each sign-up's confirmation link carries that sign-up's
  password hash and name, and confirming applies them. If someone else registered the email
  first, the mailbox owner's own link still gives the account *their* password, and the other
  pending links stop working. "Resend" can't know which pending sign-up is the owner's, so it
  sends a link to confirm the email **and choose the password**.

- Sign-up creates the account unverified; **sign-in is refused until the email is confirmed**
  (`email_not_verified`, only after the password was correct, so it reveals nothing).
- Links carry a 256-bit random single-use token. Only its SHA-256 is stored
  (`email_tokens`), with an expiry (24 h verification, 60 min reset). Issuing a new link
  invalidates older unused ones of the same kind. The web app strips the token from the
  address bar after use.
- Opening a reset link also confirms the email (it proves ownership of the mailbox).

## No account enumeration

- `/auth/register`, `/auth/forgot-password` and `/auth/resend-verification` always answer
  `202` with the same body. Email sending happens after the response, so timing is equal too.
  Registering an email that already has an account sends its owner a reset link instead.
- Wrong password and unknown email return the same `401 invalid_credentials`; for unknown
  emails a dummy Argon2 verification runs, so both take the same time.
- Known trade-off: once an account is locked (10 failures), `account_locked` tells the caller
  that the address exists. Getting there costs 10 failed logins for that address, which the
  per-IP limit slows down. We chose to give real users a clear "locked, try later or reset"
  message instead of a vague one.

## Abuse protection — `src/koffito/core/ratelimit.py`, `api/routes/auth.py`

- Per client IP: 20 auth requests per 5 minutes.
- Per email address: 5 emails per hour (register, resend, forgot).
- **Lockout**: 10 failed logins lock the account for 15 minutes (`account_locked`); a password
  reset clears it.
- Data routes keep their per-user limits (read / write / report / admin).
- The limiter is in memory per process; behind several replicas, plug in a shared store with
  the same `hit()` interface.
- The client IP comes from `X-Forwarded-For` when the request arrives from an address in
  `FORWARDED_ALLOW_IPS` (Docker image default `*`, i.e. any). If clients can reach the
  container without going through your reverse proxy, they can fake that header and dodge the
  per-IP limit, so in production set `FORWARDED_ALLOW_IPS` to the proxy's address.

## Authorization (who may see and do what)

The backend is the **only** database client. For each request it opens a transaction and sets
`app.user_id` (transaction-local, so it can never leak into another request). SQL functions
read it with `app.uid()` and enforce the rules (`db/migrations/001_schema.sql`):

- A user reads and writes only their own profile, settings, survey and participations. Table
  writes in the repositories always filter on the id from the token, never on a body field.
  Request bodies with unknown fields are refused (`422`).
- Groupmates' profiles and the café of a blind coffee talk become visible only after
  `reveal_at` (`shares_revealed_group`, `can_see_venue`, `get_my_events`).
- Joining requires a completed survey, an open future event, free capacity and no overlapping
  coffee talk (`join_event`); ratings require having attended (`attended_event`).
- **Admin** routes depend on `require_admin`, which asks the database (`is_admin()`). The flag
  can only be changed from the server (`python -m koffito.cli make-admin`), never through the
  API.
- `tests/test_access_rules.py` checks each of these rules against a real database.

Café staff (`venue_staff`, set only by `cli add-venue-staff`) see reservations at their own
cafés through `venue_reservations()`: time, headcount, status/notes and, per guest, **only
email and accept time** — never names, ages or survey answers. `venue_respond()` checks the
caller staffs the group's café and answers "not found" otherwise, so ids can't be probed.

## SQL injection

`src/koffito/db/database.py`: every value is sent as a bound parameter. Table, column and
function names must match `^[a-z_][a-z0-9_]*$` and are quoted with `psycopg.sql.Identifier`.
Sort and filter operators come from a fixed list. Fixed SQL statements live in the code and
never include user input. Unit tests try injection strings against all of these.

## Transport and headers

- Production refuses to start without `ENFORCE_HTTPS=true` and explicit `TRUSTED_HOSTS`.
  HTTPS redirect and HSTS are on.
- Every response carries `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY` and
  `Referrer-Policy: no-referrer`. Auth responses are `Cache-Control: no-store`.
- Secrets (`AUTH_JWT_SECRET`, `DATABASE_URL`, SMTP password) are `SecretStr` and never appear
  in logs or error responses. Unhandled errors return a generic message.

## Tests

`uv run pytest` runs 88 tests against a real Postgres:

- `test_auth_flow.py`: every account and session flow.
- `test_access_rules.py`: the authorization rules.
- `test_security_units.py`: token forgery, password policy and injection attempts.
- `test_jobs_db.py`: the background jobs.
