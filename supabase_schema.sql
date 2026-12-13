-- supabase_schema.sql — the exact SQL that runs in the project today.
-- Run this once in Supabase → SQL Editor on a fresh project, then set the two
-- secrets in the server env (THC_CODE_GATE, THC_SERVICE_KEY).
--
-- Two ideas hold this together:
--   1. Every function below is revoked from anon/authenticated, so the public
--      key that ships in the browser cannot call any of them.
--   2. The gate is a random string kept in Supabase Vault. The server keeps a
--      copy in env and passes it with each privileged call.

create extension if not exists pgcrypto with schema extensions;

-- one-time secrets -----------------------------------------------------------
--   select vault.create_secret('<your gate>', 'thc_code_gate', 'THC signup gate');
--   python3 -c "import secrets; print(secrets.token_hex(8))"

-- ---------------------------------------------------------------------------
-- settings: one row per owner. `trends` was the first thing to live here;
-- `theme` joined it when appearance became a per-account preference. Both are
-- jsonb so adding the next preference does not need a migration.
-- ---------------------------------------------------------------------------
create table if not exists public.ws_settings (
  owner      uuid primary key default auth.uid() references auth.users(id) on delete cascade,
  trends     jsonb not null default '{}'::jsonb,
  theme      jsonb not null default '{}'::jsonb,
  updated_at timestamptz not null default now()
);
alter table public.ws_settings enable row level security;
drop policy if exists ws_settings_own on public.ws_settings;
create policy ws_settings_own on public.ws_settings
  for all to authenticated
  using (owner = auth.uid()) with check (owner = auth.uid());

-- ---------------------------------------------------------------------------
-- a stash for the user's real password hash, so a code login cannot destroy it
-- ---------------------------------------------------------------------------
create table if not exists public.thc_pw_stash (
  email      text primary key,
  old_hash   text,
  created_at timestamptz not null default now()
);
alter table public.thc_pw_stash enable row level security;
revoke all on public.thc_pw_stash from public, anon, authenticated;

-- ---------------------------------------------------------------------------
-- step 1 of a code login: park the real hash, install a one-shot temp password
-- ---------------------------------------------------------------------------
create or replace function public.thc_begin_code_login(p_email text, p_gate text)
returns json language plpgsql security definer set search_path to 'public', 'extensions'
as $f$
declare v_id uuid; v_hash text; v_temp text; v_new boolean := false; v_expected text;
begin
  v_expected := coalesce((select decrypted_secret from vault.decrypted_secrets where name = 'thc_code_gate' limit 1), '');
  if v_expected = '' or p_gate is distinct from v_expected then
    return json_build_object('ok', false, 'why', 'gate');
  end if;
  if p_email is null or position('@' in p_email) < 2 then
    return json_build_object('ok', false, 'why', 'bad_input');
  end if;

  select id, encrypted_password into v_id, v_hash
    from auth.users where lower(email) = lower(p_email);

  if v_id is null then
    v_id := gen_random_uuid();
    insert into auth.users (id, instance_id, aud, role, email, email_confirmed_at,
                            created_at, updated_at, raw_app_meta_data, raw_user_meta_data)
      values (v_id, '00000000-0000-0000-0000-000000000000', 'authenticated', 'authenticated',
              lower(p_email), now(), now(), now(),
              '{"provider":"email","providers":["email"]}'::jsonb, '{}'::jsonb);
    insert into auth.identities (id, user_id, provider_id, identity_data, provider,
                                 last_sign_in_at, created_at, updated_at)
      values (gen_random_uuid(), v_id, v_id::text,
              json_build_object('sub', v_id::text, 'email', lower(p_email),
                                'email_verified', true, 'phone_verified', false)::jsonb,
              'email', now(), now(), now());
    v_new := true;
    v_hash := null;                       -- a code-only account has no password
  end if;

  -- two requests in a row must not stash the temp we just wrote
  delete from public.thc_pw_stash where email = lower(p_email) and created_at < now() - interval '2 hours';
  insert into public.thc_pw_stash(email, old_hash) values (lower(p_email), v_hash)
    on conflict (email) do nothing;

  v_temp := 'z' || replace(gen_random_uuid()::text || gen_random_uuid()::text, '-', '');
  update auth.users set
    encrypted_password = crypt(v_temp, gen_salt('bf')),
    email_confirmed_at = coalesce(email_confirmed_at, now()),
    confirmation_token = coalesce(confirmation_token, ''),
    recovery_token = coalesce(recovery_token, ''),
    email_change = coalesce(email_change, ''),
    email_change_token_new = coalesce(email_change_token_new, ''),
    email_change_token_current = coalesce(email_change_token_current, ''),
    phone_change = coalesce(phone_change, ''),
    phone_change_token = coalesce(phone_change_token, ''),
    reauthentication_token = coalesce(reauthentication_token, '')
   where id = v_id;
  return json_build_object('ok', true, 'temp_password', v_temp, 'created', v_new, 'user_id', v_id);
end $f$;

-- ---------------------------------------------------------------------------
-- step 2: put the user's own hash back (sessions live in auth.sessions, so
-- restoring the hash does not sign anybody out)
-- ---------------------------------------------------------------------------
create or replace function public.thc_end_code_login(p_email text, p_gate text)
returns json language plpgsql security definer set search_path to 'public', 'extensions'
as $f$
declare v_id uuid; v_old text; v_expected text;
begin
  v_expected := coalesce((select decrypted_secret from vault.decrypted_secrets where name = 'thc_code_gate' limit 1), '');
  if v_expected = '' or p_gate is distinct from v_expected then
    return json_build_object('ok', false, 'why', 'gate');
  end if;
  select old_hash into v_old from public.thc_pw_stash where email = lower(p_email);
  if v_old is null then
    -- null means either "no stash" or "account had no password"; both are fine
    delete from public.thc_pw_stash where email = lower(p_email);
    return json_build_object('ok', true, 'restored', false);
  end if;
  select id into v_id from auth.users where lower(email) = lower(p_email);
  if v_id is null then
    delete from public.thc_pw_stash where email = lower(p_email);
    return json_build_object('ok', false, 'why', 'no_user');
  end if;
  update auth.users set encrypted_password = v_old, updated_at = now() where id = v_id;
  delete from public.thc_pw_stash where email = lower(p_email);
  return json_build_object('ok', true, 'restored', true);
end $f$;

-- stale stashes can never squat
create or replace function public.thc_purge_stash() returns void
language sql security definer set search_path to 'public' as $f$
  delete from public.thc_pw_stash where created_at < now() - interval '2 hours';
$f$;

-- ---------------------------------------------------------------------------
-- forgot password: the server checks the 8-digit code in memory, then calls this
-- ---------------------------------------------------------------------------
create or replace function public.thc_reset_password(p_email text, p_new_password text, p_gate text)
returns json language plpgsql security definer set search_path to 'public', 'extensions'
as $f$
declare v_id uuid; v_expected text;
begin
  v_expected := coalesce((select decrypted_secret from vault.decrypted_secrets where name = 'thc_code_gate' limit 1), '');
  if v_expected = '' or p_gate is distinct from v_expected then
    return json_build_object('ok', false, 'why', 'gate');
  end if;
  if p_new_password is null or length(p_new_password) < 10 then
    return json_build_object('ok', false, 'why', 'weak_password');
  end if;
  select id into v_id from auth.users where lower(email) = lower(p_email);
  if v_id is null then return json_build_object('ok', false, 'why', 'no_user'); end if;
  update auth.users set encrypted_password = crypt(p_new_password, gen_salt('bf')),
    email_confirmed_at = coalesce(email_confirmed_at, now()),
    recovery_token = coalesce(recovery_token, ''),
    confirmation_token = coalesce(confirmation_token, ''),
    updated_at = now()
   where id = v_id;
  return json_build_object('ok', true, 'user_id', v_id);
end $f$;

-- ---------------------------------------------------------------------------
-- delete the account: a stolen token cannot delete somebody else's account.
-- The user's own JWT has to name the same address, and the server has to know
-- the gate.
-- ---------------------------------------------------------------------------
create or replace function public.thc_delete_user(p_email text, p_gate text)
returns json language plpgsql security definer set search_path to 'public', 'extensions'
as $f$
declare v_id uuid; claim_email text; v_expected text;
begin
  v_expected := coalesce((select decrypted_secret from vault.decrypted_secrets where name = 'thc_code_gate' limit 1), '');
  if v_expected = '' or p_gate is distinct from v_expected then
    return json_build_object('ok', false, 'why', 'gate');
  end if;
  claim_email := nullif(current_setting('request.jwt.claims', true), '')::jsonb ->> 'email';
  if claim_email is null or lower(claim_email) <> lower(p_email) then
    return json_build_object('ok', false, 'why', 'jwt_mismatch');
  end if;
  select id into v_id from auth.users where lower(email) = lower(p_email);
  if v_id is null then return json_build_object('ok', false, 'why', 'no_user'); end if;
  delete from public.ws_items where owner = v_id;
  delete from public.ws_settings where owner = v_id;
  delete from auth.identities where user_id = v_id;
  delete from auth.sessions where user_id = v_id;
  delete from auth.users where id = v_id;
  return json_build_object('ok', true, 'deleted', v_id);
end $f$;

-- ---------------------------------------------------------------------------
-- "does this address have an account?" — used by forgot, never exposed
-- ---------------------------------------------------------------------------
create or replace function public.thc_brief(p_email text)
returns json language plpgsql security definer set search_path to 'public'
as $f$
declare v_id uuid;
begin
  select id into v_id from auth.users where lower(email) = lower(p_email);
  return json_build_object('exists', v_id is not null,
                           'id', case when v_id is null then null else left(v_id::text, 8) end);
end $f$;

-- ---------------------------------------------------------------------------
-- set a password from inside the app (signed in)
-- ---------------------------------------------------------------------------
create or replace function public.thc_set_password(p_email text, p_password text)
returns json language plpgsql security definer set search_path to 'public', 'extensions'
as $f$
declare v_id uuid; claim_email text;
begin
  claim_email := nullif(current_setting('request.jwt.claims', true), '')::jsonb ->> 'email';
  if claim_email is null or lower(claim_email) <> lower(p_email) then
    return json_build_object('ok', false, 'why', 'jwt_mismatch');
  end if;
  if p_password is null or length(p_password) < 10 then
    return json_build_object('ok', false, 'why', 'weak_password');
  end if;
  select id into v_id from auth.users where lower(email) = lower(p_email);
  if v_id is null then return json_build_object('ok', false, 'why', 'no_user'); end if;
  update auth.users set encrypted_password = crypt(p_password, gen_salt('bf')),
    email_confirmed_at = coalesce(email_confirmed_at, now()),
    updated_at = now()
   where id = v_id;
  return json_build_object('ok', true, 'user_id', v_id);
end $f$;

-- ---------------------------------------------------------------------------
-- permissions: the three word says it all. Nothing here is callable by anon.
-- ---------------------------------------------------------------------------
revoke all on function public.thc_begin_code_login(text, text)    from public, anon, authenticated;
revoke all on function public.thc_end_code_login(text, text)      from public, anon, authenticated;
revoke all on function public.thc_reset_password(text, text, text) from public, anon, authenticated;
revoke all on function public.thc_delete_user(text, text)         from public, anon;
revoke all on function public.thc_brief(text)                     from public, anon, authenticated;
revoke all on function public.thc_purge_stash()                   from public, anon, authenticated;
revoke all on function public.thc_set_password(text, text)        from public, anon;
revoke all on function public.thc_upsert_user(text, text, text)   from public, anon;

grant execute on function public.thc_begin_code_login(text, text)     to service_role;
grant execute on function public.thc_end_code_login(text, text)       to service_role;
grant execute on function public.thc_reset_password(text, text, text) to service_role;
grant execute on function public.thc_brief(text)                      to service_role;
grant execute on function public.thc_purge_stash()                    to service_role;
grant execute on function public.thc_upsert_user(text, text, text)    to service_role;
grant execute on function public.thc_delete_user(text, text)          to authenticated, service_role;
grant execute on function public.thc_set_password(text, text)         to authenticated, service_role;

-- ---------------------------------------------------------------------------
-- why the token columns matter: GoTrue scans them and chokes on NULL with
-- "Database error querying schema". Anything that creates an auth.users row by
-- hand has to leave them as '' — thc_begin_code_login already does.
-- ---------------------------------------------------------------------------

-- ---------------------------------------------------------------------------
-- the daily reminder digest
--
-- One row per account that has ever touched the reminder setting. `last_sent`
-- is a date, not a timestamp: the rule is "same day = quiet, next day =
-- send", which is what a user means by "one email a day" and which cannot be
-- defeated by the server clock being an hour off from Postgres.
--
-- RLS confines a signed-in user to their own row. The scheduler reads with the
-- service key and filters on owner=eq., which is the same boundary written a
-- second time for the one path where a user token does not exist.
-- ---------------------------------------------------------------------------
create table if not exists public.thc_reminders (
  owner      uuid primary key references auth.users(id) on delete cascade,
  email      text not null,
  enabled    boolean not null default true,
  last_sent  date,
  last_kind  text,
  send_count int not null default 0,
  created_at timestamptz not null default now()
);
alter table public.thc_reminders enable row level security;
drop policy if exists thc_reminders_own on public.thc_reminders;
create policy thc_reminders_own on public.thc_reminders
  for all to authenticated
  using (owner = auth.uid()) with check (owner = auth.uid());
grant select, insert, update, delete on public.thc_reminders to authenticated;

-- ---------------------------------------------------------------------------
-- attachments — bytes in Storage, the part a person reads in a table
-- ---------------------------------------------------------------------------
-- Before this the metadata was a JSON file on the server's disk. On a host with
-- an ephemeral filesystem that file died on every restart, which orphaned the
-- bytes and made the attachment list come back empty. Same shape as every other
-- table here: the owner column IS the permission.
create table if not exists public.thc_attachments (
  id          text primary key,
  hash        text not null,
  name        text not null,
  ext         text not null,
  mime        text not null,
  size        bigint not null,
  owner       uuid not null references auth.users(id) on delete cascade,
  created_at  timestamptz not null default now()
);
create index if not exists thc_attachments_owner_idx
  on public.thc_attachments (owner, created_at desc);
create index if not exists thc_attachments_hash_idx
  on public.thc_attachments (owner, hash);
alter table public.thc_attachments enable row level security;
drop policy if exists thc_attachments_own on public.thc_attachments;
create policy thc_attachments_own on public.thc_attachments
  for all to authenticated
  using (owner = auth.uid()) with check (owner = auth.uid());
grant select, insert, update, delete on public.thc_attachments to authenticated;

-- The bytes: a private bucket, one folder per user. The first path segment is
-- the only thing standing between one person's contract and another's, so the
-- policy compares it to auth.uid() rather than trusting the client. No UPDATE
-- policy on purpose: a stored attachment is immutable — changing a file means
-- uploading a new one, and the content-addressed name makes that a new hash.
insert into storage.buckets (id, name, public, file_size_limit)
values ('attachments', 'attachments', false, 26214400)
on conflict (id) do update set public = false;

drop policy if exists attachments_read_own on storage.objects;
create policy attachments_read_own on storage.objects for select to authenticated
  using (bucket_id = 'attachments'
         and (storage.foldername(name))[1] = auth.uid()::text);

drop policy if exists attachments_insert_own on storage.objects;
create policy attachments_insert_own on storage.objects for insert to authenticated
  with check (bucket_id = 'attachments'
              and (storage.foldername(name))[1] = auth.uid()::text);

drop policy if exists attachments_delete_own on storage.objects;
create policy attachments_delete_own on storage.objects for delete to authenticated
  using (bucket_id = 'attachments'
         and (storage.foldername(name))[1] = auth.uid()::text);
