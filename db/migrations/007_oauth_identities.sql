-- Sign in with Google (OAuth 2.0 / OpenID Connect). An identity is the provider's stable
-- subject id, never the email (emails can change hands); the account it opens is ours.
create table public.oauth_identities (
  provider text not null check (provider in ('google')),
  subject text not null check (char_length(subject) between 1 and 255),
  user_id uuid not null references public.users (id) on delete cascade,
  email citext,
  created_at timestamptz not null default now(),
  primary key (provider, subject)
);
create index idx_oauth_identities_user on public.oauth_identities (user_id);
