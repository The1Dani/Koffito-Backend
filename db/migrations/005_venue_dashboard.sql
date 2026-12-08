-- Café dashboard: staff of a café see the reservations made there and accept or deny them.
--
-- Staff are linked to cafés with `python -m koffito.cli add-venue-staff <email> <venue id>`
-- (the API never writes this table). What staff see is deliberately small: when, how many
-- people, the reservation status/notes, and for each guest only their email and when they
-- accepted (first confirmation) — no names, ages, survey answers or other profile data.
create table public.venue_staff (
  user_id uuid not null references public.profiles (id) on delete cascade,
  venue_id uuid not null references public.venues (id) on delete cascade,
  created_at timestamptz not null default now(),
  primary key (user_id, venue_id)
);
create index idx_venue_staff_venue on public.venue_staff (venue_id);

-- A café that denied a group is remembered so venue assignment never offers it again.
alter table public.groups
  add column denied_venue_ids uuid[] not null default '{}';

create or replace function public.is_venue_staff(vid uuid)
returns boolean language sql stable set search_path = public
as $$
  select exists (select 1 from public.venue_staff where user_id = app.uid() and venue_id = vid);
$$;

-- get_me also lists the cafés the user works at (empty for nearly everyone).
create or replace function public.get_me()
returns jsonb language sql stable set search_path = public
as $$
  select public.get_public_profile(app.uid())
    || jsonb_build_object(
         'isAdmin', coalesce(p.is_admin, false),
         'onboarded', p.onboarded_at is not null,
         'settings', jsonb_build_object(
           'notificationsEnabled', coalesce(s.notifications_enabled, true),
           'remindersEnabled', coalesce(s.reminders_enabled, true)
         ),
         'venues', coalesce((
           select jsonb_agg(jsonb_build_object('id', v.id, 'name', v.name) order by v.name)
           from public.venue_staff vs join public.venues v on v.id = vs.venue_id
           where vs.user_id = p.id
         ), '[]'::jsonb)
       )
  from public.profiles p
  left join public.user_settings s on s.user_id = p.id
  where p.id = app.uid();
$$;

-- Reservations at the caller's cafés: upcoming ones and those from the last 12 hours.
create or replace function public.venue_reservations()
returns setof jsonb language sql stable set search_path = public
as $$
  select jsonb_build_object(
    'id', g.id,
    'venueId', v.id,
    'venueName', v.name,
    'eventAt', e.event_at,
    'status', g.reservation_status,
    'notes', g.reservation_notes,
    'people', coalesce(guests.total, 0),
    'guests', coalesce(guests.list, '[]'::jsonb)
  )
  from public.groups g
  join public.events e on e.id = g.event_id
  join public.venues v on v.id = g.venue_id
  join public.venue_staff vs on vs.venue_id = g.venue_id and vs.user_id = app.uid()
  left join lateral (
    select
      count(*)::int as total,
      jsonb_agg(
        jsonb_build_object('email', u.email::text, 'acceptedAt', ep.confirmed_24h_at)
        order by ep.confirmed_24h_at nulls last, u.email
      ) as list
    from public.event_participants ep
    join public.users u on u.id = ep.user_id
    where ep.group_id = g.id and ep.status not in ('cancelled', 'declined', 'no_show')
  ) guests on true
  where e.status not in ('draft', 'cancelled')
    and e.event_at > now() - interval '12 hours'
  order by e.event_at, g.id;
$$;

-- Accept or deny one reservation. Denying hands the group back to venue assignment, which
-- skips every café that already said no.
create or replace function public.venue_respond(p_group_id uuid, p_accept boolean, p_notes text default null)
returns void language plpgsql set search_path = public
as $$
declare
  v_uid uuid := app.uid();
  v_group public.groups%rowtype;
  v_event public.events%rowtype;
begin
  if v_uid is null then
    raise exception 'not_authenticated';
  end if;
  select * into v_group from public.groups where id = p_group_id for update;
  -- Same answer for "no such group" and "not your café", so ids can't be probed.
  if not found or v_group.venue_id is null or not public.is_venue_staff(v_group.venue_id) then
    raise exception 'not_venue_staff';
  end if;
  select * into v_event from public.events where id = v_group.event_id for update;
  if v_event.status in ('draft', 'cancelled', 'completed') or v_event.event_at <= now() then
    raise exception 'reservation_closed';
  end if;

  if p_accept then
    update public.groups
      set reservation_status = 'confirmed', reserved_by = v_uid,
          reservation_notes = nullif(trim(coalesce(p_notes, '')), '')
    where id = p_group_id;
    -- Every group has a confirmed table → the event is confirmed.
    update public.events set status = 'confirmed'
    where id = v_event.id and status = 'matched'
      and not exists (
        select 1 from public.groups
        where event_id = v_event.id and reservation_status <> 'confirmed'
      );
  else
    update public.groups
      set denied_venue_ids = array_append(denied_venue_ids, venue_id),
          venue_id = null, reservation_status = 'pending', reserved_by = null,
          reservation_notes = nullif(trim(coalesce(p_notes, '')), '')
    where id = p_group_id;
    update public.events set status = 'matched' where id = v_event.id and status = 'confirmed';
  end if;
end;
$$;
