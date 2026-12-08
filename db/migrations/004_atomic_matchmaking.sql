-- Matchmaking writes everything for one event in a single transaction.
--
-- Before: the job inserted groups, assigned members and flipped the event in separate commits,
-- so a crash or a second job runner could leave half-matched events, and someone joining or
-- leaving mid-run could end up in no group or in a group they had left.
-- Now the job plans the groups in Python and hands the whole plan to apply_event_matches(),
-- which locks the event and the participants, checks the plan still describes exactly who is
-- waiting, and writes all of it or nothing (the next tick plans again).
create or replace function public.apply_event_matches(p_event_id uuid, p_groups jsonb)
returns int
language plpgsql set search_path = public
as $$
declare
  v_status public.event_status;
  v_ids uuid[];
  v_waiting int;
  v_group jsonb;
  v_group_id uuid;
  v_created int := 0;
begin
  -- Background jobs only (no signed-in user).
  if app.uid() is not null then
    raise exception 'not_allowed';
  end if;
  -- Same lock join_event takes, so nobody joins while the plan is applied.
  select status into v_status from public.events where id = p_event_id for update;
  if not found or v_status <> 'open' then
    raise exception 'event_not_open';
  end if;
  if jsonb_typeof(p_groups) <> 'array' or jsonb_array_length(p_groups) = 0 then
    raise exception 'stale_plan';
  end if;
  select coalesce(array_agg(member::uuid), '{}') into v_ids
  from jsonb_array_elements(p_groups) as g, jsonb_array_elements_text(g) as member;
  if cardinality(v_ids) <> (select count(distinct id) from unnest(v_ids) as id) then
    raise exception 'stale_plan';
  end if;

  perform 1 from public.event_participants where event_id = p_event_id for update;
  select count(*) into v_waiting
  from public.event_participants
  where event_id = p_event_id and status = 'joined' and group_id is null;
  -- The plan must cover exactly the people still waiting: nobody left, nobody new.
  if v_waiting <> cardinality(v_ids) or exists (
    select 1 from unnest(v_ids) as planned(id)
    where not exists (
      select 1 from public.event_participants ep
      where ep.id = planned.id and ep.event_id = p_event_id
        and ep.status = 'joined' and ep.group_id is null
    )
  ) then
    raise exception 'stale_plan';
  end if;

  for v_group in select value from jsonb_array_elements(p_groups) loop
    if jsonb_array_length(v_group) < 2 then
      raise exception 'stale_plan';
    end if;
    insert into public.groups (event_id) values (p_event_id) returning id into v_group_id;
    update public.event_participants
      set group_id = v_group_id, status = 'matched'
    where id in (select member::uuid from jsonb_array_elements_text(v_group) as member);
    v_created := v_created + 1;
  end loop;
  update public.events set status = 'matched' where id = p_event_id;
  return v_created;
end;
$$;
