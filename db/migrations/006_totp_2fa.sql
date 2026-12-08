-- Two-factor sign-in with an authenticator app (TOTP, RFC 6238). Required for admin routes.
--
-- totp_secret is encrypted by the backend (AES-GCM, key derived from AUTH_JWT_SECRET) and only
-- counts once totp_enabled_at is set (the user typed a valid code). totp_last_step stops a code
-- from being used twice. refresh_tokens.mfa remembers that a sign-in passed the code step, so
-- the access tokens refreshed from it keep saying so.
alter table public.users
  add column if not exists totp_secret text,
  add column if not exists totp_enabled_at timestamptz,
  add column if not exists totp_last_step bigint;

alter table public.refresh_tokens
  add column if not exists mfa boolean not null default false;
