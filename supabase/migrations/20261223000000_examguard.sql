-- ExamGuard cloud storage: one row per car (settings, calibrations, alerts, map).
-- Tables are closed to everyone. The server goes through the two functions below,
-- which need a secret only the server has (the database keeps just its SHA-256).

create table public.examguard_cars (
  id text primary key check (id ~ '^[0-9a-f]{64}$'),     -- SHA-256 of the car code
  state jsonb not null default '{}'::jsonb,
  session text,                                          -- the connection allowed to write
  updated_at timestamptz not null default now()
);
create table public.examguard_server (
  id boolean primary key default true check (id),
  secret_sha256 text not null
);
alter table public.examguard_cars enable row level security;
alter table public.examguard_server enable row level security;
revoke all on public.examguard_cars, public.examguard_server from anon, authenticated;

-- p_session given: a car connected, so create the row and make this its only writer.
-- Returns null when the car is unknown.
create function public.examguard_load(p_secret text, p_id text, p_session text default null)
returns jsonb language plpgsql security definer set search_path = '' as $$
declare result jsonb;
begin
  if not exists (select 1 from public.examguard_server
                 where secret_sha256 = encode(sha256(convert_to(p_secret, 'UTF8')), 'hex')) then
    raise exception 'forbidden' using errcode = '42501';
  end if;
  if p_session is not null then
    insert into public.examguard_cars as c (id, session) values (p_id, p_session)
      on conflict (id) do update set session = excluded.session, updated_at = now()
      returning c.state into result;
  else
    select c.state into result from public.examguard_cars c where c.id = p_id;
  end if;
  return result;
end $$;

-- Saves only while p_session is still the car's newest connection (null: an edit
-- made from the dashboard while the car is off). Returns whether it saved.
create function public.examguard_save(p_secret text, p_id text, p_state jsonb, p_session text default null)
returns boolean language plpgsql security definer set search_path = '' as $$
begin
  if not exists (select 1 from public.examguard_server
                 where secret_sha256 = encode(sha256(convert_to(p_secret, 'UTF8')), 'hex')) then
    raise exception 'forbidden' using errcode = '42501';
  end if;
  if octet_length(p_state::text) > 2000000 then
    raise exception 'state too large';
  end if;
  update public.examguard_cars set state = p_state, updated_at = now()
    where id = p_id and (p_session is null or session = p_session);
  return found;
end $$;

revoke all on function public.examguard_load(text, text, text) from public;
revoke all on function public.examguard_save(text, text, jsonb, text) from public;
grant execute on function public.examguard_load(text, text, text) to anon;
grant execute on function public.examguard_save(text, text, jsonb, text) to anon;
